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
