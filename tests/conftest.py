"""Pytest configuration and shared fixtures.

Uses an in-memory fake Supabase so no network calls are made in tests.
"""
from __future__ import annotations

import copy
import os
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from postgrest.exceptions import APIError

# Ensure safe default environment variables exist during module collection
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")
os.environ.setdefault("ADMIN_API_KEY", "test-admin-key")
os.environ.setdefault("INTERNAL_MCP_TOKEN", "test-internal-token")

from maneki.config import get_settings
from maneki.rate_limit import limiter

# ── Settings override ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def override_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject safe test values for all required settings."""
    test_env = {
        "SUPABASE_URL": "https://test.supabase.co",
        "SUPABASE_SERVICE_KEY": "test-service-key",
        "ADMIN_API_KEY": "test-admin-key",
        "INTERNAL_MCP_TOKEN": "test-internal-token",
        "TABLE_PASSES_REQUIRED": "false",
        "NVIDIA_API_KEY": "fixture-only-key",
    }
    for key, val in test_env.items():
        monkeypatch.setenv(key, val)

    # Clear lru_cache so each test gets fresh settings
    get_settings.cache_clear()
    limiter.reset()
    yield
    get_settings.cache_clear()


# ── Fake Supabase ─────────────────────────────────────────────────────────────

class FakeQueryBuilder:
    """Minimal chainable fake for supabase-py query builders."""

    def __init__(self, store: list[dict[str, Any]], table_name: str | None = None) -> None:
        self._store = store
        self._table_name = table_name
        self._order_by: list[tuple[str, bool]] = []
        self._filters: list[tuple[str, Any]] = []
        self._limit: int | None = None
        self._data: list[dict[str, Any]] | None = None
        self._update: dict[str, Any] | None = None
        self._delete = False

    def select(self, *args: str, **kwargs: Any) -> FakeQueryBuilder:
        return self

    def insert(self, data: dict[str, Any] | list[dict[str, Any]]) -> FakeQueryBuilder:
        rows = data if isinstance(data, list) else [data]
        if self._table_name == "feedback":
            existing = {row.get("order_id") for row in self._store}
            if any(row.get("order_id") in existing for row in rows):
                raise APIError({"code": "23505", "message": "duplicate feedback"})
        if self._table_name == "messages":
            now = datetime.now(UTC)
            latest = max((row["created_at"] for row in self._store), default=now.isoformat())
            for row in rows:
                now = max(now, datetime.fromisoformat(latest)) + timedelta(microseconds=1)
                row.setdefault("created_at", now.isoformat())
                latest = row["created_at"]
        self._store.extend(rows)
        self._data = rows
        return self

    def update(self, data: dict[str, Any]) -> FakeQueryBuilder:
        self._update = data
        return self

    def delete(self) -> FakeQueryBuilder:
        self._delete = True
        return self

    def is_(self, col: str, val: str) -> FakeQueryBuilder:
        self._filters.append((col, None if val == "null" else val))
        return self

    def eq(self, col: str, val: Any) -> FakeQueryBuilder:
        self._filters.append((col, val))
        return self

    def in_(self, col: str, vals: list[Any]) -> FakeQueryBuilder:
        self._filters.append((col, ("in", vals)))
        return self

    def gte(self, col: str, value: Any) -> FakeQueryBuilder:
        self._filters.append((col, ("gte", value)))
        return self

    def gt(self, col: str, value: Any) -> FakeQueryBuilder:
        self._filters.append((col, ("gt", value)))
        return self

    def limit(self, n: int) -> FakeQueryBuilder:
        self._limit = n
        return self

    def order(self, col: str, desc: bool = False, **kwargs: Any) -> FakeQueryBuilder:
        self._order_by.append((col, desc))
        return self

    def _matching_rows(self) -> list[dict[str, Any]]:
        rows = self._store
        for col, cond in self._filters:
            if isinstance(cond, tuple) and len(cond) == 2:
                op, val = cond
                if op == "in":
                    rows = [r for r in rows if r.get(col) in val or str(r.get(col)) in [str(v) for v in val]]
                elif op == "gte":
                    rows = [r for r in rows if r.get(col) is not None and r.get(col) >= val]
                elif op == "gt":
                    rows = [r for r in rows if r.get(col) is not None and r.get(col) > val]
                elif op == "lte":
                    rows = [r for r in rows if r.get(col) is not None and r.get(col) <= val]
                elif op == "ilike":
                    pat = str(val).replace("%", "").lower()
                    rows = [r for r in rows if pat in str(r.get(col, "")).lower()]
            else:
                rows = [
                    r for r in rows
                    if r.get(col) == cond or str(r.get(col)) == str(cond)
                ]
        for col, desc in reversed(self._order_by):
            rows = sorted(rows, key=lambda row: str(row.get(col, "")), reverse=desc)
        if self._limit is not None:
            rows = rows[: self._limit]
        return rows

    def execute(self) -> MagicMock:
        result = MagicMock()
        if self._update is not None or self._delete:
            self._data = self._matching_rows()
            for row in self._data:
                if self._delete:
                    self._store.remove(row)
                elif self._update is not None:
                    row.update(self._update)
        if self._data is not None:
            result.data = self._data
        else:
            result.data = self._matching_rows()
        return result


class FakeSupabase:
    """In-memory Supabase client for unit tests."""

    def __init__(self) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def table(self, name: str) -> FakeQueryBuilder:
        return FakeQueryBuilder(self._tables[name], name)

    def _report(self, name: str, params: dict[str, Any]) -> dict[str, Any]:
        rid = params["p_restaurant_id"]
        start = datetime.fromisoformat(params["p_start"]) if params.get("p_start") else datetime.min.replace(tzinfo=UTC)
        end = datetime.fromisoformat(params["p_end"]) if params.get("p_end") else datetime.max.replace(tzinfo=UTC)

        def in_range(row: dict[str, Any]) -> bool:
            return start <= datetime.fromisoformat(row["created_at"]) < end

        orders = [row for row in self._tables["orders"] if str(row.get("restaurant_id")) == rid]
        if name == "report_feedback":
            ids = {row["id"] for row in orders}
            reviews = [row for row in self._tables["feedback"] if row["order_id"] in ids and in_range(row)]
            ratings = [row["rating"] for row in reviews if row.get("rating")]
            counts = {str(stars): ratings.count(stars) for stars in range(1, 6)}
            comments = [row for row in sorted(reviews, key=lambda r: r["created_at"], reverse=True) if row.get("comment")][:10]
            return {
                "total_feedback": len(reviews), "total_reviews": len(reviews),
                "average_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
                "rating_breakdown": counts, "distribution": counts,
                "recent_comments": [row["comment"] for row in comments], "detailed_comments": comments,
            }

        orders = [row for row in orders if in_range(row)]
        billed = [row for row in orders if row["status"] == "billed"]
        revenue = round(sum(float(row["total_amount"]) for row in billed), 2)
        dishes: Counter[str] = Counter()
        item_revenue: dict[str, float] = defaultdict(float)
        dates: dict[str, dict[str, Any]] = {}
        for row in orders:
            date = datetime.fromisoformat(row["created_at"]).astimezone(ZoneInfo(params["p_timezone"])).date().isoformat()
            entry = dates.setdefault(date, {"date": date, "orders": 0, "revenue": 0.0})
            entry["orders"] += 1
            if row["status"] == "billed":
                entry["revenue"] += float(row["total_amount"])
            if row["status"] != "cancelled":
                for item in row["items"]:
                    dishes[item["name"]] += item["qty"]
                    item_revenue[item["name"]] += item["qty"] * item["price"]
        return {
            "total_orders": len(orders), "total_revenue": revenue,
            "average_order_value": round(revenue / len(billed), 2) if billed else 0,
            "top_items": [{"name": dish, "sold": qty, "quantity": qty, "revenue": round(item_revenue[dish], 2)}
                          for dish, qty in dishes.most_common(10)],
            "timeline": [dates[date] for date in sorted(dates)],
            "orders_by_status": Counter(row["status"] for row in orders),
        }

    def rpc(self, name: str, params: dict[str, Any] | None = None) -> Any:
        if name in ("report_sales", "report_feedback") and params:
            query = MagicMock()
            query.execute.return_value.data = self._report(name, params)
            return query
        if name == "identify_dining_session" and params:
            session = next(row for row in self._tables["sessions"] if row["id"] == params["p_session_id"])
            phone = params["p_phone"]
            customer = next((row for row in self._tables["customers"]
                             if row["phone"] == phone and row["restaurant_id"] == session["restaurant_id"]), None)
            if session.get("customer_id"):
                if customer is None or customer["id"] != session["customer_id"]:
                    raise APIError({"message": "customer_already_linked"})
                return FakeQueryBuilder([customer])
            if customer is None:
                customer = {
                    "id": str(uuid4()), "restaurant_id": session["restaurant_id"], "phone": phone,
                    "name": params["p_name"] or "Customer", "visit_count": 1,
                    "preferences": params["p_preferences"] or [],
                }
                self._tables["customers"].append(customer)
            else:
                customer["visit_count"] += 1
            session["customer_id"] = customer["id"]
            return FakeQueryBuilder([customer])
        if name == "confirm_dining_draft" and params:
            return self._confirm_dining_draft(params)
        if name == "dining_draft" and params:
            sid = str(params["p_session_id"])
            session = next((row for row in self._tables["sessions"] if row["id"] == sid), None)
            if not session:
                raise APIError({"message": "session_expired"})
            rid = str(session["restaurant_id"])
            op = str(params.get("p_op", ""))
            item_name = str(params.get("p_name") or "")
            qty = int(params.get("p_qty") or 1)
            price = float(params.get("p_price") or 0.0)
            instructions = str(params.get("p_instructions") or "")
            name_lc = item_name.lower()

            # Find or create open draft
            drafts = [
                d for d in self._tables["order_drafts"]
                if str(d.get("session_id")) == sid
                and str(d.get("restaurant_id")) == rid
                and d.get("status") == "open"
            ]
            expected_draft = params.get("p_draft_id")
            if expected_draft and (
                not drafts or drafts[0]["id"] != expected_draft
                or (params.get("p_revision") is not None and drafts[0].get("revision", 0) != params["p_revision"])
            ):
                raise APIError({"message": "draft_changed"})
            if drafts:
                draft = drafts[0]
            else:
                draft = {
                    "id": str(uuid4()),
                    "session_id": sid,
                    "restaurant_id": rid,
                    "items": [],
                    "status": "open",
                    "revision": 0,
                    "order_id": None,
                    "created_at": datetime.now(UTC).isoformat(),
                    "updated_at": datetime.now(UTC).isoformat(),
                }
                self._tables["order_drafts"].append(draft)

            items: list[dict[str, Any]] = list(draft.get("items") or [])

            if op == "clear":
                items = []

            elif op == "remove":
                items = [it for it in items if it.get("name", "").lower() != name_lc]

            elif op == "add":
                found = False
                for i, it in enumerate(items):
                    if it.get("name", "").lower() == name_lc:
                        items[i] = {**it, "qty": it.get("qty", 0) + qty, "price": price}
                        if instructions:
                            items[i]["instructions"] = instructions
                        found = True
                        break
                if not found:
                    items.append({"name": item_name, "qty": qty, "price": price, "instructions": instructions})

            elif op == "set":
                if qty == 0:
                    items = [it for it in items if it.get("name", "").lower() != name_lc]
                else:
                    found = False
                    for i, it in enumerate(items):
                        if it.get("name", "").lower() == name_lc:
                            items[i] = {**it, "qty": qty, "price": price}
                            if params.get("p_instructions") is not None:
                                items[i]["instructions"] = instructions
                            found = True
                            break
                    if not found:
                        items.append({"name": item_name, "qty": qty, "price": price, "instructions": instructions})

            if draft["items"] != items:
                draft["items"] = items
                draft["revision"] += 1
            return FakeQueryBuilder([draft])

        return FakeQueryBuilder([])

    def _confirm_dining_draft(self, params: dict[str, Any]) -> MagicMock:
        result = MagicMock()
        draft = next((draft for draft in self._tables["order_drafts"]
                      if draft["id"] == params["p_draft_id"] and draft["session_id"] == params["p_session_id"]), None)
        if not draft:
            result.execute.return_value.data = {"error": "draft_not_found"}
        elif draft.get("order_id"):
            order = next(order for order in self._tables["orders"] if order["id"] == draft["order_id"])
            result.execute.return_value.data = {"order": order}
        elif draft["revision"] != params["p_revision"]:
            result.execute.return_value.data = {"error": "draft_changed"}
        elif not draft["items"]:
            result.execute.return_value.data = {"error": "empty_draft"}
        else:
            result.execute.return_value.data = self._place_draft(draft)
        return result

    def _place_draft(self, draft: dict[str, Any]) -> dict[str, Any]:
        items = []
        for line in draft["items"]:
            menu = next((row for row in self._tables["menu_items"]
                         if row["name"] == line["name"] and row["restaurant_id"] == draft["restaurant_id"]), None)
            if not menu or not menu.get("is_available", True):
                return {"error": "item_unavailable", "item": line["name"]}
            items.append({**line, "price": menu["price"]})
        if items != draft["items"]:
            draft["items"] = items
            draft["revision"] += 1
            return {"error": "draft_changed"}
        session = next(session for session in self._tables["sessions"] if session["id"] == draft["session_id"])
        order = {
            "id": str(uuid4()), "restaurant_id": session["restaurant_id"], "customer_id": session.get("customer_id"),
            "table_number": session["table_number"], "items": items,
            "total_amount": sum(item["price"] * item["qty"] for item in items),
            "status": "pending", "payment_method": "cash", "created_at": datetime.now(UTC).isoformat(),
        }
        self._tables["orders"].append(order)
        draft.update(status="confirmed", order_id=order["id"])
        return {"order": order}

    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        """Helper: pre-populate a table.

        Deep-copies rows so that in-place updates during tests do not mutate
        module-level fixture data (SAMPLE_MENU, etc.) shared across test functions.
        """
        self._tables[table].extend(copy.deepcopy(rows))

    def clear(self, table: str) -> None:
        self._tables[table].clear()


@pytest.fixture
def fake_db() -> FakeSupabase:
    return FakeSupabase()


@pytest.fixture(autouse=True)
def patch_db(fake_db: FakeSupabase) -> None:
    """Replace the real Supabase client with FakeSupabase for every test."""
    from maneki import db as db_module

    db_module.set_db_override(fake_db)  # type: ignore[arg-type]
    yield
    db_module.set_db_override(None)
