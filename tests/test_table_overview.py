"""Regression coverage for the staff table view and split visit balances."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient

from maneki import staff_api
from maneki.config import get_settings
from maneki.main import app
from maneki.services import table_overview
from maneki.staff_api import Staff, StaffRole, staff_identity


def test_table_view_keeps_drafts_and_visit_balances_separate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TABLE_PASSES_REQUIRED", "true")
    get_settings.cache_clear()
    restaurant = uuid4()
    now = datetime.now(UTC)
    recent = (now - timedelta(minutes=3)).isoformat()
    earlier = (now - timedelta(hours=2)).isoformat()
    datasets = {
        "restaurant_tables": [
            {"table_number": 3, "label": "Window", "is_active": True},
            {"table_number": 4, "label": None, "is_active": False},
        ],
        "sessions": [
            {"id": "new-visit", "table_number": 3, "created_at": earlier, "verification_requested_at": recent, "order_drafts": [
                {"updated_at": recent, "items": [
                    {"name": "Matcha", "qty": 2, "price": "150.50", "instructions": "No ice"},
                ]},
            ]},
            {"id": "browsing", "table_number": 5, "created_at": recent, "order_drafts": []},
        ],
        "orders": [
            {"id": "received-1", "table_number": 3, "status": "preparing", "total_amount": "60.10",
             "created_at": recent, "order_drafts": [{"session_id": "new-visit"}]},
            {"id": "received-2", "table_number": 3, "status": "pending", "total_amount": "20.20",
             "created_at": recent, "order_drafts": [{"session_id": "new-visit"}]},
            {"id": "older-1", "table_number": 3, "status": "delivered", "total_amount": 320,
             "created_at": earlier, "order_drafts": [{"session_id": "older-visit"}]},
            {"id": "legacy-1", "table_number": 6, "status": "delivered", "total_amount": 75,
             "created_at": earlier, "order_drafts": []},
        ],
        "staff_requests": [
            {"table_number": 3, "session_id": "older-visit", "kind": "bill", "status": "acknowledged",
             "payment_method": "upi", "created_at": earlier},
            {"table_number": 3, "session_id": "new-visit", "kind": "staff", "status": "pending",
             "payment_method": None, "created_at": recent},
        ],
    }
    queried = set()

    def database(request: httpx.Request) -> httpx.Response:
        table = request.url.path.rsplit("/", 1)[-1]
        queried.add(table)
        params = request.url.params
        assert request.method == "GET"
        assert params["restaurant_id"] == "eq." + str(restaurant)
        assert params["limit"] == "500"
        if table == "orders":
            assert params["status"] == "in.(pending,preparing,ready,delivered)"
            assert params["order_drafts.status"] == "eq.confirmed"
        if table == "sessions":
            assert params["expires_at"].startswith("gt.")
            assert params["order_drafts.updated_at"].startswith("gte.")
            assert params["order_drafts.status"] == "eq.open"
            assert "order_drafts.not.is.null" in params["or"]
        if table == "staff_requests":
            assert params["status"] == "in.(pending,acknowledged)"
        return httpx.Response(200, json=datasets[table])

    with httpx.Client(base_url="http://tables.test", transport=httpx.MockTransport(database)) as http:
        client = SyncPostgrestClient("http://tables.test", http_client=http)
        monkeypatch.setattr(table_overview, "get_db", lambda: SimpleNamespace(table=client.from_))
        monkeypatch.setitem(app.dependency_overrides, staff_identity, lambda: Staff(
            id=uuid4(), restaurant_id=restaurant, username="manager", role="admin",
        ))
        response = TestClient(app).get("/staff/tables", params={"restaurant_id": str(uuid4())})

    assert response.status_code == 200, response.text
    assert queried == set(datasets)
    result = response.json()
    assert result["activity_minutes"] == 20
    tables = {table["table_number"]: table for table in result["tables"]}
    assert set(tables) == {3, 4, 5, 6}
    newer, older = tables[3]["visits"]
    assert newer["has_recent_activity"] is True
    assert newer["pending_verification"] == {"session_id": "new-visit", "requested_at": recent}
    assert newer["draft_items"] == [{"name": "Matcha", "qty": 2}]
    assert newer["draft_total"] == 301
    assert newer["amount_due"] == 80.30
    assert [order["status"] for order in newer["orders"]] == ["preparing", "pending"]
    assert newer["requests"][0]["kind"] == "staff"
    assert older["has_recent_activity"] is False
    assert older["pending_verification"] is None
    assert older["amount_due"] == 320
    assert older["requests"][0]["payment_method"] == "upi"
    assert tables[4]["visits"] == [] and tables[4]["is_enabled"] is False
    assert tables[5]["visits"][0]["draft_items"] == []
    assert tables[6]["visits"][0]["amount_due"] == 75


@pytest.mark.parametrize("role", ["kds", "bot_manager"])
def test_table_view_requires_admin(monkeypatch: pytest.MonkeyPatch, role: StaffRole) -> None:
    client = TestClient(app)
    assert client.get("/staff/tables").status_code == 401
    staff = Staff(id=uuid4(), restaurant_id=uuid4(), username="staff", role=role)
    monkeypatch.setitem(app.dependency_overrides, staff_identity, lambda: staff)
    assert client.get("/staff/tables").status_code == 403


def test_kitchen_bill_preview_is_optional_and_scoped_to_each_visit(monkeypatch: pytest.MonkeyPatch) -> None:
    restaurant = uuid4()
    queue = [
        {"id": "bill-1", "session_id": "visit-1", "kind": "bill", "table_number": 3, "status": "pending"},
        {"id": "bill-2", "session_id": "visit-2", "kind": "bill", "table_number": 3, "status": "acknowledged"},
        {"id": "call-3", "session_id": "visit-3", "kind": "staff", "table_number": 3, "status": "pending"},
    ]
    drafts = [
        {"session_id": "visit-1", "orders": {"id": "draft-1", "status": "ready", "total_amount": "40.10"}},
        {"session_id": "visit-1", "orders": {"id": "draft-2", "status": "delivered", "total_amount": "20.20"}},
        {"session_id": "visit-2", "orders": {"id": "draft-3", "status": "delivered", "total_amount": "130"}},
    ]
    queried = []

    def database(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        queried.append(request.url.path)
        assert params["restaurant_id"] == "eq." + str(restaurant)
        if request.url.path.endswith("/staff_requests"):
            assert params["status"] == "in.(pending,acknowledged)"
            return httpx.Response(200, json=queue)
        assert request.url.path.endswith("/order_drafts")
        assert params["orders.restaurant_id"] == "eq." + str(restaurant)
        assert params["session_id"] == "in.(visit-1,visit-2)"
        assert params["orders.status"] == "in.(pending,preparing,ready,delivered)"
        return httpx.Response(200, json=drafts)

    with httpx.Client(base_url="http://tables.test", transport=httpx.MockTransport(database)) as http:
        postgrest = SyncPostgrestClient("http://tables.test", http_client=http)
        for module in (staff_api, table_overview):
            monkeypatch.setattr(module, "get_db", lambda: SimpleNamespace(table=postgrest.from_))
        staff = Staff(id=uuid4(), restaurant_id=restaurant, username="cook", role="kds")
        monkeypatch.setitem(app.dependency_overrides, staff_identity, lambda: staff)
        client = TestClient(app)
        basic = client.get("/staff/requests")
        result = client.get("/staff/requests", params={"include_bills": "true"})

    assert basic.status_code == 200 and basic.json()["requests"] == queue
    assert result.status_code == 200, result.text
    assert queried == ["/staff_requests", "/staff_requests", "/order_drafts"]
    first, second, call = result.json()["requests"]
    assert first["bill"]["amount_due"] == 60.30
    assert first["bill"]["waiting_rounds"] == 1
    assert second["bill"]["amount_due"] == 130
    assert second["bill"]["waiting_rounds"] == 0
    assert "bill" not in call
