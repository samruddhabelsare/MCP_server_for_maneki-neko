"""Regression coverage for the browser-facing dining and staff contracts."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from maneki.main import app
from tests.conftest import FakeSupabase


def _table(fake_db: FakeSupabase) -> str:
    restaurant = str(uuid4())
    fake_db.seed("restaurant_tables", [{
        "id": str(uuid4()), "restaurant_id": restaurant, "table_number": 3, "is_active": True,
    }])
    return restaurant


def _visit(client: TestClient, restaurant: str) -> tuple[str, dict[str, str]]:
    response = client.post("/sessions", json={"restaurant_id": restaurant, "table_number": 3, "guest": True})
    assert response.status_code == 200, response.text
    session = response.json()
    return session["session_id"], {"Authorization": "Bearer " + session["session_token"]}


def test_two_rounds_recover_with_signed_token_and_stable_confirmations(fake_db: FakeSupabase) -> None:
    restaurant = _table(fake_db)
    fake_db.seed("menu_items", [{
        "id": str(uuid4()), "restaurant_id": restaurant, "name": "Special Tea", "category": "Drinks",
        "price": 15, "is_available": True,
    }])
    client = TestClient(app)
    session, authorization = _visit(client, restaurant)
    path = f"/sessions/{session}"
    assert client.get(path + "/state", headers={"Authorization": f"Bearer {session}"}).status_code == 401

    order_ids = []
    for qty in (1, 2):
        initial = client.get(path + "/state", headers=authorization).json()["draft"]
        updated = client.patch(path + "/draft/items/Special%20Tea", headers=authorization, json={
            "draft_id": initial["draft_id"], "revision": initial["revision"], "qty": qty,
        })
        assert updated.status_code == 200, updated.text
        draft = updated.json()["draft"]
        intent = {"draft_id": draft["draft_id"], "revision": draft["revision"]}
        for _attempt in range(2):
            placed = client.post(path + "/confirm", headers=authorization, json=intent)
            assert placed.status_code == 200, placed.text
            order = placed.json()["order"]
            assert order["total_amount"] == 15 * qty
            if _attempt == 0:
                order_ids.append(order["id"])
            else:
                assert order["id"] == order_ids[-1]

    state = client.get(path + "/state", headers=authorization).json()
    assert [order["id"] for order in state["orders"]] == order_ids
    assert state["outstanding_total"] == 45
    other_session, other_token = _visit(client, restaurant)
    status = f"/orders/{order_ids[0]}/status"
    assert client.get(status, params={"session_id": session}, headers=authorization).status_code == 200
    assert client.get(status, params={"session_id": other_session}, headers=other_token).status_code == 404
    feedback = client.post(f"/orders/{order_ids[0]}/feedback", headers=other_token,
                           params={"session_id": other_session}, json={"rating": 5})
    assert feedback.status_code == 404


def test_profile_requires_verified_phone(fake_db: FakeSupabase) -> None:
    restaurant = _table(fake_db)
    client = TestClient(app)
    unverified = client.post("/sessions", json={"restaurant_id": restaurant, "table_number": 3, "phone": "9999900000"})
    assert unverified.status_code == 401
    session, authorization = _visit(client, restaurant)
    fake_db.auth = SimpleNamespace(get_user=lambda token: SimpleNamespace(user=SimpleNamespace(
        phone="919999900000", phone_confirmed_at="verified" if token == "verified-token" else None,
    )))
    path = f"/sessions/{session}/identify"
    assert client.post(path, headers=authorization, json={"access_token": "unverified"}).status_code == 401
    response = client.post(path, headers=authorization, json={"access_token": "verified-token", "name": "Meera"})
    assert response.status_code == 200, response.text
    assert response.json()["customer"]["phone"] == "+91-99999-00000"


def test_kitchen_login_restricts_role_and_restaurant(fake_db: FakeSupabase) -> None:
    restaurant = str(uuid4())
    fake_db.seed("restaurants", [{"id": restaurant, "code": "TOKYO", "name": "Tokyo"}])
    fake_db.seed("restaurant_credentials", [
        {"id": str(uuid4()), "restaurant_id": restaurant, "username": username, "role": role,
         "pin_hash": hashlib.sha256(b"test-pin").hexdigest()}
        for username, role in [("kitchen", "kds"), ("manager", "admin")]
    ])
    own_item, foreign_item = str(uuid4()), str(uuid4())
    fake_db.seed("menu_items", [
        {"id": item, "restaurant_id": tenant, "name": "Tea", "category": "Drinks", "price": 10,
         "is_available": True}
        for item, tenant in [(own_item, restaurant), (foreign_item, str(uuid4()))]
    ])
    client = TestClient(app)
    credentials = {"restaurant_code": "TOKYO", "username": "kitchen", "pin": "test-pin"}
    signed_in = client.post("/staff/login", json=credentials)
    assert signed_in.status_code == 200, signed_in.text
    authorization = {"Authorization": "Bearer " + signed_in.json()["token"]}
    active = "/admin/orders/active"
    assert client.get(active, params={"restaurant_id": restaurant}, headers=authorization).status_code == 200
    assert client.get(active, params={"restaurant_id": str(uuid4())}, headers=authorization).status_code == 403
    assert client.get("/staff/customers", headers=authorization).status_code == 403
    assert client.get("/staff/requests", headers=authorization).status_code == 200
    assert client.patch(f"/admin/menu/{own_item}/availability", headers=authorization,
                        json={"is_available": False}).status_code == 403

    credentials["username"] = "manager"
    manager = client.post("/staff/login", json=credentials).json()
    admin = {"Authorization": "Bearer " + manager["token"]}
    assert client.patch(f"/admin/menu/{foreign_item}/price", headers=admin, json={"price": 20}).status_code == 403
    assert client.patch(f"/admin/menu/{own_item}/price", headers=admin, json={"price": 20}).status_code == 200
