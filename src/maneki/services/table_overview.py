"""Read-only view of recent dining activity and amounts due by table."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from postgrest import SyncSelectRequestBuilder

from maneki.config import get_settings
from maneki.db import get_db
from maneki.services.bots import active_waiter_character
from maneki.services.conversations import REPLY_FAILURE_EVENT, REPLY_TURN_EVENT, TABLE_CHAT_HOURS

ACTIVITY_MINUTES = 20
REPLY_WAIT_SECONDS = 60
UNPAID_STATUSES = ["pending", "preparing", "ready", "delivered"]
CHAT_COLUMNS = (
    "chat:conversations(messages!inner(id,role,content,tool_name,created_at),"
    "turns:messages(id,content,created_at))"
)


@dataclass
class Visit:
    has_recent_activity: bool = False
    last_activity_at: datetime | None = None
    draft_items: list[dict[str, Any]] = field(default_factory=list)
    draft_total: Decimal = Decimal("0")
    orders: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)
    started_at: datetime | None = None
    expires_at: datetime | None = None
    character: str | None = None
    chat_events: list[dict[str, Any]] = field(default_factory=list)
    reply_turn: dict[str, Any] | None = None
    pending_verification: dict[str, str] | None = None

    def record_activity(self, value: str | None) -> None:
        if value:
            timestamp = datetime.fromisoformat(value)
            if self.last_activity_at is None or timestamp > self.last_activity_at:
                self.last_activity_at = timestamp

    def summary(self) -> dict[str, Any]:
        amount_due = sum((Decimal(str(order["amount"])) for order in self.orders), Decimal("0"))
        return {
            "has_recent_activity": self.has_recent_activity,
            "last_activity_at": self.last_activity_at,
            "draft_items": self.draft_items,
            "draft_total": float(round(self.draft_total, 2)),
            "amount_due": float(amount_due),
            "orders": self.orders,
            "requests": self.requests,
        }


def _rows(query: SyncSelectRequestBuilder) -> list[dict[str, Any]]:
    page_size = 500
    rows: list[dict[str, Any]] = []
    query = query.order("id")
    while True:
        offset = len(rows)
        page = cast(list[dict[str, Any]], query.range(offset, offset + page_size - 1).execute().data)
        rows.extend(page)
        if len(page) < page_size:
            return rows


def load_bill_previews(restaurant_id: UUID, session_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Show the same per-visit rounds that the settlement procedure checks."""
    if not session_ids:
        return {}
    db = get_db()
    rid = str(restaurant_id)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for offset in range(0, len(session_ids), 100):
        drafts = _rows(
            db.table("order_drafts").select("session_id,orders!inner(id,status,total_amount)")
            .eq("restaurant_id", rid).eq("status", "confirmed")
            .in_("session_id", session_ids[offset : offset + 100])
            .eq("orders.restaurant_id", rid).in_("orders.status", UNPAID_STATUSES)
        )
        for draft in drafts:
            order = draft["orders"]
            grouped[draft["session_id"]].append({
                "id": order["id"], "status": order["status"], "amount": order["total_amount"] or 0,
            })

    previews = {}
    for session_id in session_ids:
        orders = grouped[session_id]
        previews[session_id] = {
            "orders": orders,
            "amount_due": float(sum((Decimal(str(order["amount"])) for order in orders), Decimal("0"))),
            "waiting_rounds": sum(order["status"] != "delivered" for order in orders),
        }
    return previews


def _with_chat(
    query: SyncSelectRequestBuilder, rid: str, since: str,
) -> SyncSelectRequestBuilder:
    return (
        query.eq("chat.restaurant_id", rid).gte("chat.messages.created_at", since)
        .or_(f"role.in.(user,assistant),and(role.eq.tool,tool_name.eq.{REPLY_FAILURE_EVENT})",
             reference_table="chat.messages")
        .order("created_at", desc=True, foreign_table="chat.messages")
        .order("id", desc=True, foreign_table="chat.messages")
        .limit(2, foreign_table="chat.messages")
        .eq("chat.turns.role", "tool").eq("chat.turns.tool_name", REPLY_TURN_EVENT)
        .gte("chat.turns.created_at", since)
        .order("created_at", desc=True, foreign_table="chat.turns")
        .order("id", desc=True, foreign_table="chat.turns")
        .limit(1, foreign_table="chat.turns")
    )


def _record_session(visit: Visit, session: dict[str, Any]) -> None:
    visit.started_at = datetime.fromisoformat(session["created_at"])
    visit.expires_at = datetime.fromisoformat(session["expires_at"])
    visit.character = active_waiter_character(session["character"] or "neko")
    visit.record_activity(session["created_at"])
    chat = session["chat"]
    # PostgREST can represent the back-reference as a one-to-one or a one-to-many.
    if isinstance(chat, list):
        chat = chat[0] if chat else None
    if chat:
        visit.chat_events = chat["messages"]
        turns = chat.get("turns") or []
        visit.reply_turn = turns[0] if turns else None
        for message in visit.chat_events:
            visit.record_activity(message["created_at"])


def _collect_activity(
    restaurant_id: UUID, now: datetime, *, include_chat: bool = False,
) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Visit]]]:
    db = get_db()
    rid = str(restaurant_id)
    cutoff = now - timedelta(minutes=ACTIVITY_MINUTES)
    show_guest_verification = not include_chat and get_settings().table_passes_required

    configured = {
        row["table_number"]: row
        for row in _rows(db.table("restaurant_tables").select("table_number,label,is_active").eq("restaurant_id", rid))
    }
    visits: dict[int, dict[str, Visit]] = defaultdict(dict)

    columns = "id,table_number,created_at,seated_at,order_drafts(items,updated_at)"
    if show_guest_verification:
        columns += ",verification_requested_at"
    if include_chat:
        columns += ",character,expires_at," + CHAT_COLUMNS
    query = (
        db.table("sessions").select(columns)
        .eq("restaurant_id", rid).gt("expires_at", now.isoformat())
        .eq("order_drafts.restaurant_id", rid).eq("order_drafts.status", "open")
        .gte("order_drafts.updated_at", cutoff.isoformat())
    )
    active = f"created_at.gte.{cutoff.isoformat()},order_drafts.not.is.null"
    if show_guest_verification:
        active += ",verification_requested_at.not.is.null"
    if include_chat:
        query = _with_chat(query, rid, cutoff.isoformat())
        active += ",chat.not.is.null"
    for session in _rows(query.or_(active)):
        visit = Visit(has_recent_activity=True)
        requested_at = session.get("verification_requested_at")
        if (
            show_guest_verification and requested_at and session.get("seated_at") is None
            and configured.get(session["table_number"], {}).get("is_active")
        ):
            visit.pending_verification = {"session_id": session["id"], "requested_at": requested_at}
        visit.record_activity(session["created_at"])
        if include_chat:
            _record_session(visit, session)
        for draft in session["order_drafts"]:
            visit.record_activity(draft["updated_at"])
            for item in draft["items"] or []:
                visit.draft_items.append({"name": item["name"], "qty": item["qty"]})
                visit.draft_total += Decimal(str(item["price"])) * item["qty"]
        visits[session["table_number"]][session["id"]] = visit

    orders_table = get_settings().orders_table
    columns = "id,table_number,status,total_amount,created_at"
    if orders_table == "orders":
        columns += ",order_drafts(session_id)"
    orders = db.table(orders_table).select(columns).eq("restaurant_id", rid).in_("status", UNPAID_STATUSES)
    if orders_table == "orders":
        orders = orders.eq("order_drafts.restaurant_id", rid).eq("order_drafts.status", "confirmed")
    for order in _rows(orders):
        links = order.get("order_drafts") or []
        # Legacy orders can lack a visit link. Keep each balance separate in that case.
        key = links[0]["session_id"] if len(links) == 1 else "order:" + order["id"]
        visit = visits[order["table_number"]].setdefault(key, Visit())
        visit.record_activity(order["created_at"])
        amount = order["total_amount"] or 0
        visit.orders.append({
            "id": order["id"], "status": order["status"], "amount": amount, "created_at": order["created_at"],
        })

    requests = _rows(
        db.table("staff_requests").select("table_number,session_id,kind,status,payment_method,created_at")
        .eq("restaurant_id", rid).in_("status", ["pending", "acknowledged"])
    )
    for request in requests:
        visit = visits[request["table_number"]].setdefault(request["session_id"], Visit())
        visit.record_activity(request["created_at"])
        visit.requests.append({key: request[key] for key in ("kind", "status", "payment_method", "created_at")})

    if include_chat:
        # Orders and unresolved requests can keep an older visit on the board.
        older = {
            key: (number, visit)
            for number, table in visits.items()
            for key, visit in table.items()
            if not key.startswith("order:") and (
                visit.started_at is None or (visit.started_at < cutoff and not visit.chat_events)
            )
        }
        keys = list(older)
        history_cutoff = (now - timedelta(hours=TABLE_CHAT_HOURS)).isoformat()
        for offset in range(0, len(keys), 100):
            query = (db.table("sessions").select("id,table_number,created_at,character,expires_at," + CHAT_COLUMNS)
                     .eq("restaurant_id", rid).in_("id", keys[offset:offset + 100]))
            for session in _rows(_with_chat(query, rid, history_cutoff)):
                number, visit = older[session["id"]]
                if number == session["table_number"]:
                    _record_session(visit, session)

    return configured, visits


def load_table_overview(restaurant_id: UUID) -> dict[str, Any]:
    now = datetime.now(UTC)
    configured, visits = _collect_activity(restaurant_id, now)
    tables = []
    for number in sorted(configured.keys() | visits.keys()):
        table = configured.get(number, {})
        recent_first = sorted(
            visits.get(number, {}).values(),
            key=lambda visit: visit.last_activity_at or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        tables.append({
            "table_number": number,
            "label": table.get("label"),
            "is_enabled": table.get("is_active"),
            "visits": [
                {**visit.summary(), "pending_verification": visit.pending_verification}
                for visit in recent_first
            ],
        })
    return {"as_of": now, "activity_minutes": ACTIVITY_MINUTES, "tables": tables}


def _waiter_status(visit: Visit, now: datetime) -> dict[str, str] | None:
    if not visit.chat_events or not visit.expires_at or visit.expires_at <= now:
        return None

    latest = visit.chat_events[0]
    sent_at = datetime.fromisoformat(latest["created_at"])
    turn = visit.reply_turn
    if turn:
        started_at = datetime.fromisoformat(turn["created_at"])
        # An assistant message may finish an older request. New guest input and
        # failures before a turn could be created can supersede a tracked turn.
        if (latest["role"] == "assistant" or sent_at <= started_at) and (
            started_at >= now - timedelta(minutes=ACTIVITY_MINUTES)
        ):
            state = turn["content"]
            if state == "responding" and (now - started_at).total_seconds() >= REPLY_WAIT_SECONDS:
                state = "overdue"
            return {"state": state, "since": turn["created_at"]}

    if sent_at < now - timedelta(minutes=ACTIVITY_MINUTES):
        return None
    if latest["tool_name"] == REPLY_FAILURE_EVENT:
        status = "timed_out" if latest["content"] == "timed_out" else "failed"
    else:
        status = "waiting" if latest["role"] == "user" else "replied"
    return {"state": status, "since": latest["created_at"]}


def _bot_visit(key: str, visit: Visit, now: datetime) -> dict[str, Any]:
    orders = [order["status"] for order in visit.orders]
    kitchen = sum(status in ("pending", "preparing") for status in orders)
    ready = orders.count("ready")
    served = orders.count("delivered")
    draft_qty = sum(item["qty"] for item in visit.draft_items)
    bill = next((request["status"] for request in visit.requests if request["kind"] == "bill"), None)
    stage = next(stage for stage, present in (
        ("bill_requested", bill), ("ready", ready), ("in_kitchen", kitchen), ("building_order", draft_qty),
        ("served", served), ("browsing", True),
    ) if present)

    attention = [
        {"kind": "staff_request", "status": request["status"], "since": request["created_at"]}
        for request in visit.requests if request["kind"] == "staff"
    ]
    waiter = _waiter_status(visit, now)
    if waiter:
        state = waiter["state"]
        since = waiter["since"]
        if state in ("timed_out", "failed", "interrupted"):
            attention.append({"kind": f"reply_{state}", "since": since})
        if state == "overdue" or (state == "waiting" and
                                 (now - datetime.fromisoformat(since)).total_seconds() >= REPLY_WAIT_SECONDS):
            attention.append({"kind": "waiting_for_reply", "since": since})

    visible = next((message for message in visit.chat_events if message["role"] in ("user", "assistant")), None)
    message = (
        {"role": visible["role"], "content": visible["content"][:180], "created_at": visible["created_at"]}
        if visible else None
    )
    return {
        "session_id": key if visit.started_at else None,
        "started_at": visit.started_at,
        "last_activity_at": visit.last_activity_at,
        "character": visit.character,
        "stage": stage,
        "draft_qty": draft_qty,
        "kitchen_rounds": kitchen,
        "ready_rounds": ready,
        "served_rounds": served,
        "bill_status": bill,
        "last_message": message,
        "waiter_status": waiter,
        "attention": attention,
    }


def load_bot_tables(restaurant_id: UUID) -> dict[str, Any]:
    """Project shared activity into a read-only view for the bot manager."""
    now = datetime.now(UTC)
    configured, visits = _collect_activity(restaurant_id, now, include_chat=True)
    return {"as_of": now, "activity_minutes": ACTIVITY_MINUTES, "tables": [
        {
            "table_number": number,
            "label": configured.get(number, {}).get("label"),
            "visits": [_bot_visit(key, visit, now) for key, visit in table.items()],
        }
        for number, table in sorted(visits.items())
    ]}
