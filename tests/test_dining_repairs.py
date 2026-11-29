"""Regression cases from the restaurant workflow audit."""
import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from maneki.api import _observe_chat_reply
from maneki.config import get_settings
from maneki.main import app
from maneki.models import Session
from maneki.services.conversations import REPLY_TURN_EVENT, ReplyTurn, save_reply_turn
from maneki.services.staff_passwords import hash_staff_pin, verify_staff_pin
from maneki.services.token import issue_table_pass
from maneki.staff_api import Staff, staff_identity
from tests.conftest import FakeSupabase


def test_staff_secrets_are_salted_and_verifiable() -> None:
    secret = "fixture-long-passphrase"
    first, second = hash_staff_pin(secret), hash_staff_pin(secret)
    assert first.startswith("$argon2id$") and first != second
    assert verify_staff_pin(secret, first) == (True, False)
    assert verify_staff_pin("wrong", first) == (False, False)
    assert verify_staff_pin(secret, "invalid") == (False, False)


def test_table_pass_is_bound_to_the_current_restaurant_and_table(
    fake_db: FakeSupabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TABLE_PASSES_REQUIRED", "true")
    get_settings.cache_clear()
    restaurant = uuid4()
    fake_db.seed("restaurant_tables", [{
        "id": str(uuid4()), "restaurant_id": str(restaurant), "table_number": 4, "is_active": True,
    }])
    client = TestClient(app)
    dining = client.post("/sessions", json={
        "restaurant_id": str(restaurant), "table_number": 4, "guest": True,
    }).json()
    base = f"/sessions/{dining['session_id']}"
    auth = {"Authorization": "Bearer " + dining["session_token"]}
    assert client.get(base + "/voice-access", headers=auth).status_code == 403
    request = {"kind": "staff"}
    assert client.post(base + "/requests", json=request, headers=auth).json()["error"] == "table_pass_required"
    wrong, _ = issue_table_pass(restaurant, 5)
    assert client.post(base + "/seat", json={"table_pass": wrong}, headers=auth).status_code == 403
    right, _ = issue_table_pass(restaurant, 4)
    assert client.post(base + "/seat", json={"table_pass": right}, headers=auth).json()["table_verified"] is True
    assert client.get(base + "/voice-access", headers=auth).status_code == 200


def test_session_creation_limit_is_enforced() -> None:
    client = TestClient(app)
    body = {"restaurant_id": str(uuid4()), "table_number": 1}
    for _ in range(60):
        assert client.post("/sessions", json=body).status_code == 404
    assert client.post("/sessions", json=body).status_code == 429


def test_staff_approves_only_the_selected_guest_visit(
    fake_db: FakeSupabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TABLE_PASSES_REQUIRED", "true")
    get_settings.cache_clear()
    restaurant, another_restaurant = uuid4(), uuid4()
    fake_db.seed("restaurant_tables", [
        {"id": str(uuid4()), "restaurant_id": str(rid), "table_number": number, "is_active": True}
        for rid, number in [(restaurant, 4), (restaurant, 5), (another_restaurant, 4)]
    ])
    client = TestClient(app)
    body = {"restaurant_id": str(restaurant), "table_number": 4, "guest": True}
    guest = client.post("/sessions", json=body).json()
    other_guest = client.post("/sessions", json=body).json()
    sid = guest["session_id"]
    guest_auth = {"Authorization": "Bearer " + guest["session_token"]}
    other_guest_auth = {"Authorization": "Bearer " + other_guest["session_token"]}
    status_url = f"/sessions/{sid}/table-verification"
    approval_url = f"/staff/tables/4/visits/{sid}/verify"
    assert client.get(status_url).status_code == 401
    assert client.get(status_url, headers=other_guest_auth).status_code == 401
    assert client.get(status_url, headers=guest_auth).json()["table_verified"] is False
    assert client.post(approval_url).status_code == 401

    staff = Staff(id=uuid4(), restaurant_id=restaurant, username="staff", role="kds")
    monkeypatch.setitem(app.dependency_overrides, staff_identity, lambda: staff)
    assert client.post(approval_url).status_code == 403
    staff.role = "admin"
    assert client.post(approval_url).status_code == 404
    assert client.post(status_url, headers=other_guest_auth).status_code == 401
    assert client.post(status_url, headers=guest_auth).json()["verification_requested"] is True
    assert client.get(status_url, headers=guest_auth).json()["table_verified"] is False
    pending_at = fake_db.table("sessions").select("verification_requested_at").eq("id", sid).execute().data[0]
    assert client.post(status_url, headers=guest_auth).json()["verification_requested"] is True
    assert fake_db.table("sessions").select("verification_requested_at").eq("id", sid).execute().data[0] == pending_at
    staff.restaurant_id = another_restaurant
    assert client.post(approval_url).status_code == 404
    staff.restaurant_id = restaurant
    assert client.post(f"/staff/tables/5/visits/{sid}/verify").status_code == 404
    assert client.post(approval_url).json() == {"table_verified": True}
    assert client.get(status_url, headers=guest_auth).json()["table_verified"] is True
    assert client.get(status_url, headers=guest_auth).json()["verification_requested"] is False
    assert client.get(f"/sessions/{sid}/voice-access", headers=guest_auth).status_code == 200
    assert client.get(f"/sessions/{other_guest['session_id']}/table-verification",
                      headers=other_guest_auth).json()["table_verified"] is False
    first = fake_db.table("sessions").select("seated_at").eq("id", sid).execute().data[0]["seated_at"]
    assert client.post(approval_url).status_code == 200
    assert fake_db.table("sessions").select("seated_at").eq("id", sid).execute().data[0]["seated_at"] == first
    fake_db.table("sessions").update({"expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}).eq(
        "id", other_guest["session_id"],
    ).execute()
    assert client.post(f"/staff/tables/4/visits/{other_guest['session_id']}/verify").status_code == 404


@pytest.mark.asyncio
async def test_interrupted_chat_closes_the_waiter_status(fake_db: FakeSupabase) -> None:
    session = Session(id=uuid4(), restaurant_id=uuid4(), table_number=1,
                      expires_at=datetime.now(UTC) + timedelta(hours=1))
    turn = ReplyTurn()

    async def chat():
        turn.write = asyncio.create_task(asyncio.to_thread(
            save_reply_turn, session.id, session.restaurant_id, "Is the tea hot?", turn.id,
        ))
        await turn.write
        yield 'event: token\ndata: {"token":"Tea"}\n\n'

    observed = _observe_chat_reply(chat(), session, turn)
    await anext(observed)
    await observed.aclose()
    rows = fake_db.table("messages").select("*").eq("tool_name", REPLY_TURN_EVENT).execute().data
    assert rows[0]["content"] == "interrupted"
