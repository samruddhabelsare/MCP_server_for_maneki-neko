"""Bot Manager's visit-scoped live view and reply alerts."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient

from maneki import api
from maneki.main import app
from maneki.services import table_overview
from maneki.services.conversations import REPLY_FAILURE_EVENT, save_message
from maneki.staff_api import Staff, staff_identity
from tests.conftest import FakeSupabase


def test_bot_tables_keep_visits_separate_and_signal_current_attention(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant, first, earlier, waiting, failing, fresh = (str(uuid4()) for _ in range(6))
    now = datetime.now(UTC)
    recent = (now - timedelta(minutes=3)).isoformat()
    older = (now - timedelta(hours=1)).isoformat()
    far = (now + timedelta(hours=1)).isoformat()

    def event(role: str, content: str, timestamp: str = recent, tool: str | None = None) -> dict:
        return {"role": role, "content": content, "created_at": timestamp, "tool_name": tool}

    def visit(sid: str, number: int, messages: list[dict], started: str = recent, **extra) -> dict:
        return {"id": sid, "table_number": number, "created_at": started, "expires_at": far, "character": "Luffy",
                "order_drafts": [], "chat": {"messages": messages}, **extra}

    current = [
        visit(first, 7, [event("assistant", "Today’s tea")], order_drafts=[{
            "updated_at": recent, "items": [{"name": "Tea", "qty": 2, "price": 500}],
        }]),
        visit(waiting, 8, [event("user", "Waiting for tea?")]),
        visit(failing, 9, [
            event("tool", "internal marker", tool=REPLY_FAILURE_EVENT), event("user", "Show me the menu"),
        ]),
        visit(fresh, 10, [event("user", "Just sent", now.isoformat())]),
    ]
    previous = visit(earlier, 7, [event("assistant", "Earlier reply", older)], started=older)
    checked = []

    def database(request: httpx.Request) -> httpx.Response:
        table = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        checked.append(table)
        assert request.method == "GET"
        assert params["restaurant_id"] == "eq." + tenant
        if table == "sessions":
            assert params["chat.restaurant_id"] == "eq." + tenant
            assert params["chat.messages.limit"] == "2"
            assert REPLY_FAILURE_EVENT in params["chat.messages.or"]
            if "id" in params:
                assert params["id"] == f"in.({earlier})"
                return httpx.Response(200, json=[previous])
            assert "chat.not.is.null" in params["or"]
            return httpx.Response(200, json=current)
        rows = {
            "restaurant_tables": [{"table_number": 7, "label": "Window", "is_active": True}],
            "orders": [
                {"id": "older-round", "table_number": 7, "status": "ready", "total_amount": 200,
                 "created_at": older, "order_drafts": [{"session_id": earlier}]},
            ],
            "staff_requests": [
                {"id": "bill", "table_number": 7, "session_id": earlier, "kind": "bill", "status": "pending",
                 "created_at": recent, "payment_method": "card"},
                {"id": "call", "table_number": 7, "session_id": first, "kind": "staff", "status": "acknowledged",
                 "created_at": recent, "payment_method": None},
            ],
        }
        return httpx.Response(200, json=rows[table])

    with httpx.Client(base_url="http://bot-tables.test", transport=httpx.MockTransport(database)) as http:
        postgrest = SyncPostgrestClient("http://bot-tables.test", http_client=http)
        monkeypatch.setattr(table_overview, "get_db", lambda: SimpleNamespace(table=postgrest.from_))
        staff = Staff(id=uuid4(), restaurant_id=tenant, username="bots", role="bot_manager")
        monkeypatch.setitem(app.dependency_overrides, staff_identity, lambda: staff)
        response = TestClient(app).get("/staff/bot-tables", params={"restaurant_id": str(uuid4())})

    assert response.status_code == 200, response.text
    assert checked.count("sessions") == 2
    rows = {item["session_id"]: item for table in response.json()["tables"] for item in table["visits"]}
    assert rows[first]["stage"] == "building_order" and rows[first]["draft_qty"] == 2
    assert rows[first]["attention"][0]["status"] == "acknowledged"
    assert rows[earlier]["stage"] == "bill_requested" and rows[earlier]["ready_rounds"] == 1
    assert rows[earlier]["last_message"]["content"] == "Earlier reply"
    assert rows[waiting]["attention"][0]["kind"] == "waiting_for_reply"
    assert rows[failing]["attention"][0]["kind"] == "reply_failed"
    assert rows[failing]["last_message"]["content"] == "Show me the menu"
    assert rows[fresh]["attention"] == []
    assert "payment_method" not in response.text and "total_amount" not in response.text


def test_reply_failure_is_recorded_and_transcripts_are_scoped(
    fake_db: FakeSupabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid4()
    fake_db.seed("restaurant_tables", [{
        "id": str(uuid4()), "restaurant_id": str(tenant), "table_number": 3, "is_active": True,
    }])

    async def fake_reply(*, session_id, restaurant_id, user_message, **_):
        save_message(session_id, restaurant_id, "user", user_message)
        yield 'event: error\ndata: {"error":"llm_error"}\n\n'

    monkeypatch.setattr(api, "stream_orchestrator_chat", fake_reply)
    client = TestClient(app)
    dining = client.post("/sessions", json={
        "restaurant_id": str(tenant), "table_number": 3, "guest": True,
    }).json()
    sid = dining["session_id"]
    auth = {"Authorization": "Bearer " + dining["session_token"]}
    chat = client.post(f"/sessions/{sid}/chat", headers=auth, json={"message": "Do you serve tea?"})
    assert chat.status_code == 200 and "event: error" in chat.text
    markers = fake_db.table("messages").select("*").eq("tool_name", REPLY_FAILURE_EVENT).execute().data
    assert len(markers) == 1 and markers[0]["role"] == "tool"
    assert [row["role"] for row in client.get(f"/sessions/{sid}/messages", headers=auth).json()["messages"]] == ["user"]

    staff = Staff(id=uuid4(), restaurant_id=uuid4(), username="bots", role="bot_manager")
    path = f"/staff/bot-visits/{sid}/messages"
    assert client.get(path).status_code == 401
    monkeypatch.setitem(app.dependency_overrides, staff_identity, lambda: staff)
    assert client.get(path).status_code == 404
    staff.restaurant_id = tenant
    result = client.get(path).json()
    assert result["table_number"] == 3
    assert [row["content"] for row in result["data"]] == ["Do you serve tea?"]
    staff.role = "kds"
    assert client.get(path).status_code == 403
    assert client.get("/staff/bot-tables").status_code == 403
