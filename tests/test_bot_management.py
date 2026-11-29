"""Bot manager writes are scoped and affect new dining sessions."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from maneki.config import get_settings
from maneki.main import app
from maneki.staff_api import Staff, staff_identity
from tests.conftest import FakeSupabase


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> Staff:
    staff = Staff(id=uuid4(), restaurant_id=uuid4(), username="manager", role="bot_manager")
    monkeypatch.setitem(app.dependency_overrides, staff_identity, lambda: staff)
    return staff


def test_table_setup_and_personality_updates_apply_to_new_visits(
    fake_db: FakeSupabase, manager: Staff, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DORAEMON_FOR_ALL_TABLES", "false")
    get_settings.cache_clear()
    tenant = str(manager.restaurant_id)
    other = str(uuid4())
    table_id = str(uuid4())
    fake_db.seed("restaurant_tables", [
        {"id": table_id, "restaurant_id": tenant, "table_number": 1, "label": "Window", "is_active": True},
        {"id": str(uuid4()), "restaurant_id": tenant, "table_number": 2, "is_active": False},
        {"id": str(uuid4()), "restaurant_id": tenant, "table_number": 3, "is_active": True},
        {"id": str(uuid4()), "restaurant_id": other, "table_number": 1, "is_active": True},
    ])
    foreign_bot = str(uuid4())
    fake_db.seed("bots", [
        {"id": foreign_bot, "restaurant_id": other, "table_number": 1, "character_mode": "Naruto"},
    ])
    client = TestClient(app)

    def visit(number: int) -> dict:
        response = client.post("/sessions", json={
            "restaurant_id": tenant, "table_number": number, "character": "Goku", "guest": True,
        })
        assert response.status_code == 200, response.text
        return response.json()

    assert visit(1)["character"] == "Goku"
    catalogue = client.get("/staff/bots").json()
    assert catalogue["data"] == []
    assert [table["table_number"] for table in catalogue["tables"]] == [1, 2, 3]
    payload = {"table_number": 1, "name": "  Window waiter  ", "character_mode": "doraemon"}
    assert client.post("/staff/bots", json={**payload, "table_number": 2}).status_code == 404
    assert client.post("/staff/bots", json={**payload, "character_mode": "unsupported"}).status_code == 422
    created = client.post("/staff/bots", json=payload)
    assert created.status_code == 201, created.text
    bot = created.json()["data"]
    assert bot["id"] == table_id
    assert bot["name"] == "Window waiter"
    assert bot["battery"] is None
    assert client.post("/staff/bots", json=payload).status_code == 409

    first = visit(1)
    assert first["character"] == "Doraemon"
    assert client.patch(f"/staff/bots/{foreign_bot}", json={"character_mode": "Luffy"}).status_code == 404
    assert client.patch(f"/staff/bots/{table_id}", json={"character_mode": "Luffy"}).status_code == 200
    assert visit(1)["character"] == "Luffy"
    assert client.patch("/staff/bots", json={"character_mode": "Shinchan"}).json()["updated"] == 1
    assert visit(1)["character"] == "Shinchan"
    assert visit(3)["character"] == "Goku"
    assert fake_db.table("bots").select("*").eq("id", foreign_bot).execute().data[0]["character_mode"] == "Naruto"

    auth = {"Authorization": "Bearer " + first["session_token"]}
    old_visit = client.get(f"/sessions/{first['session_id']}/state", headers=auth)
    assert old_visit.status_code == 200, old_visit.text
    assert old_visit.json()["character"] == "Doraemon"


def test_doraemon_override_applies_to_new_and_open_visits(
    fake_db: FakeSupabase, manager: Staff, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = str(manager.restaurant_id)
    table_id = str(uuid4())
    fake_db.seed("restaurant_tables", [
        {"id": table_id, "restaurant_id": tenant, "table_number": 1, "is_active": True},
        {"id": str(uuid4()), "restaurant_id": tenant, "table_number": 2, "is_active": True},
    ])
    fake_db.seed("bots", [
        {"id": table_id, "restaurant_id": tenant, "table_number": 1, "character_mode": "Luffy"},
    ])
    client = TestClient(app)

    def visit(number: int) -> dict:
        response = client.post("/sessions", json={
            "restaurant_id": tenant, "table_number": number, "character": "Goku", "guest": True,
        })
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setenv("DORAEMON_FOR_ALL_TABLES", "false")
    get_settings.cache_clear()
    already_open = visit(1)
    assert already_open["character"] == "Luffy"

    monkeypatch.setenv("DORAEMON_FOR_ALL_TABLES", "true")
    get_settings.cache_clear()
    assert visit(1)["character"] == "Doraemon"
    assert visit(2)["character"] == "Doraemon"
    catalogue = client.get("/staff/bots").json()
    assert catalogue["doraemon_for_all_tables"] is True
    assert catalogue["data"][0]["character_mode"] == "Luffy"

    root = f"/sessions/{already_open['session_id']}"
    auth = {"Authorization": "Bearer " + already_open["session_token"]}
    assert client.get(root + "/state", headers=auth).json()["character"] == "Doraemon"
    chat = client.post(root + "/chat", headers=auth, json={"message": "Kaise ho?"})
    assert chat.status_code == 200
    assert chat.text.startswith('event: waiter\ndata: {"character": "Doraemon"}')
    assert "Main ekdum badhiya hoon" in chat.text

    monkeypatch.setenv("DORAEMON_FOR_ALL_TABLES", "false")
    get_settings.cache_clear()
    assert client.get(root + "/state", headers=auth).json()["character"] == "Luffy"
    assert visit(2)["character"] == "Goku"


def test_logs_use_recent_customer_messages_for_the_authorized_table(
    fake_db: FakeSupabase, manager: Staff,
) -> None:
    restaurant = str(manager.restaurant_id)
    other = str(uuid4())
    own_bot, foreign_bot, unassigned = str(uuid4()), str(uuid4()), str(uuid4())
    fake_db.seed("bots", [
        {"id": own_bot, "restaurant_id": restaurant, "table_number": 1},
        {"id": foreign_bot, "restaurant_id": other, "table_number": 1},
        {"id": unassigned, "restaurant_id": restaurant, "table_number": None},
    ])
    now = datetime.now(UTC)
    # The fake PostgREST builder represents embedded filters as flat keys.
    fake_db.seed("messages", [
        {"id": str(index), "role": role, "content": content, "created_at": time.isoformat(),
         "conversations.restaurant_id": tenant, "conversations.sessions.restaurant_id": session_tenant,
         "conversations.sessions.table_number": table}
        for index, (role, content, tenant, session_tenant, table, time) in enumerate([
            ("user", "What tea do you serve?", restaurant, restaurant, 1, now - timedelta(minutes=1)),
            ("assistant", "We have green tea.", restaurant, restaurant, 1, now),
            ("tool", "internal lookup", restaurant, restaurant, 1, now),
            ("user", "same restaurant, other table", restaurant, restaurant, 2, now),
            ("user", "other restaurant, same table", other, other, 1, now),
            ("user", "mismatched tenant", restaurant, other, 1, now),
            ("user", "outside retention", restaurant, restaurant, 1, now - timedelta(hours=25)),
        ])
    ])
    client = TestClient(app)
    logs = client.get(f"/staff/bots/{own_bot}/logs").json()
    assert logs["source"] == "table"
    assert [entry["role"] for entry in logs["data"]] == ["bot", "user"]
    assert [entry["message"] for entry in logs["data"]] == ["We have green tea.", "What tea do you serve?"]
    assert client.get(f"/staff/bots/{foreign_bot}/logs").status_code == 404
    assert client.get(f"/staff/bots/{unassigned}/logs").json()["data"] == []

    manager.role = "kds"
    assert client.get("/staff/bots").status_code == 403
    assert client.get(f"/staff/bots/{own_bot}/logs").status_code == 403
    assert client.patch("/staff/bots", json={"character_mode": "Naruto"}).status_code == 403
