"""Tests for M6 AI Orchestrator and Personas.

Covers:
  - Waiter personas (5 characters) & system prompt construction
  - Customer MCP tool schemas (OpenAI format)
  - Tool execution dispatcher with session binding & draft mutations
  - Conversation persistence during chat turns
  - Scripted end-to-end conversation flow (search -> add -> change qty -> ask status)
  - SSE response streaming via FastAPI POST /sessions/{id}/chat
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from maneki.config import get_settings
from maneki.main import app
from maneki.models import Customer, SessionContext
from maneki.orchestrator import (
    CUSTOMER_TOOLS,
    execute_tool_call,
    stream_orchestrator_chat,
)
from maneki.services.conversations import load_messages
from maneki.services.drafts import get_current_draft
from maneki.services.personas import (
    DEFAULT_PERSONA,
    PERSONAS,
    build_system_prompt,
    get_persona,
)
from maneki.services.token import issue_token


@pytest.fixture
def test_data(fake_db: Any) -> dict[str, Any]:
    """Seed sample data for orchestrator tests."""
    rid = uuid4()
    cid = uuid4()
    sid = uuid4()

    fake_db.seed("restaurants", [{"id": str(rid), "name": "Neko Ramen Shibuya"}])
    fake_db.seed(
        "customers",
        [
            {
                "id": str(cid),
                "restaurant_id": str(rid),
                "phone": "+91-98765-43210",
                "name": "Tanaka",
                "visit_count": 5,
                "preferences": ["spicy", "extra broth"],
            }
        ],
    )
    fake_db.seed(
        "menu_items",
        [
            {
                "id": str(uuid4()),
                "restaurant_id": str(rid),
                "name": "Chicken Ramen",
                "category": "Ramen",
                "price": 350.0,
                "is_veg": False,
                "is_spicy": False,
                "is_available": True,
            },
            {
                "id": str(uuid4()),
                "restaurant_id": str(rid),
                "name": "Spicy Tonkotsu",
                "category": "Ramen",
                "price": 420.0,
                "is_veg": False,
                "is_spicy": True,
                "is_available": True,
            },
            {
                "id": str(uuid4()),
                "restaurant_id": str(rid),
                "name": "Matcha Ice Cream",
                "category": "Dessert",
                "price": 180.0,
                "is_veg": True,
                "is_spicy": False,
                "is_available": True,
            },
        ],
    )
    fake_db.seed(
        "sessions",
        [
            {
                "id": str(sid),
                "restaurant_id": str(rid),
                "table_number": 4,
                "customer_id": str(cid),
                "character": "neko",
                "expires_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat(),
                "created_at": datetime.now(UTC).isoformat(),
            }
        ],
    )

    return {"restaurant_id": rid, "customer_id": cid, "session_id": sid}


# ── 1. Personas & Prompts ─────────────────────────────────────────────────────

def test_all_five_personas_exist() -> None:
    expected = {"neko", "butler", "chef", "anime", "zen"}
    assert set(PERSONAS.keys()) == expected
    for pid in expected:
        p = get_persona(pid)
        assert p.id == pid
        assert p.name
        assert p.tone
        assert p.greeting
        assert p.style_guidance


def test_persona_fallback_to_default() -> None:
    p = get_persona("unknown_alien_character")
    assert p.id == DEFAULT_PERSONA
    p_none = get_persona(None)
    assert p_none.id == DEFAULT_PERSONA


def test_build_system_prompt_includes_rules_and_context() -> None:
    cust = Customer(
        id=uuid4(),
        restaurant_id=uuid4(),
        phone="+91-99999-88888",
        name="Aarav",
        visit_count=3,
        preferences=["spicy"],
    )
    prompt = build_system_prompt(
        character="butler",
        customer_context=cust,
        menu_categories=["Ramen", "Dessert"],
        table_number=5,
    )
    assert "Sebastian" in prompt
    assert "TABLE 5" in prompt
    assert "Aarav" in prompt
    assert "Ramen, Dessert" in prompt
    # Domain rules checks
    assert "NEVER guess or invent dish names" in prompt
    assert "NEVER CLAIM ORDER IS CONFIRMED" in prompt
    assert "Confirm Order" in prompt
    assert "QUANTITY ACCURACY" in prompt


def test_build_system_prompt_guest_customer() -> None:
    prompt = build_system_prompt(
        character="anime",
        customer_context={"guest": True, "name": "Guest"},
        menu_categories=["Appetizers"],
        table_number=2,
    )
    assert "Chibi Aoi" in prompt
    assert "Guest customer" in prompt
    assert "TABLE 2" in prompt


# ── 2. Tool Schemas ───────────────────────────────────────────────────────────

def test_customer_tools_openai_format() -> None:
    expected_names = {
        "get_customer_context",
        "search_menu",
        "get_menu_item",
        "get_current_order",
        "add_item",
        "remove_item",
        "set_quantity",
        "clear_order",
        "get_order_status",
        "get_order_history",
        "recommend_dishes",
    }
    found_names = {t["function"]["name"] for t in CUSTOMER_TOOLS}
    assert found_names == expected_names
    for t in CUSTOMER_TOOLS:
        assert t["type"] == "function"
        assert t["function"]["description"]
        assert "parameters" in t["function"]


# ── 3. Tool Execution Dispatcher ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_execute_tool_call_add_and_mutate_draft(test_data: dict[str, Any]) -> None:
    ctx = SessionContext(
        session_id=test_data["session_id"],
        restaurant_id=test_data["restaurant_id"],
        table_number=4,
        customer_id=test_data["customer_id"],
        character="neko",
    )

    res, is_mut, updated = await execute_tool_call(
        name="add_item",
        args={"name": "Chicken Ramen", "qty": 2, "instructions": "extra hot"},
        session=ctx,
    )
    assert res["ok"] is True
    assert is_mut is True
    assert updated is not None
    assert updated["item_count"] == 2
    assert updated["total"] == 700.0


@pytest.mark.asyncio
async def test_execute_tool_call_search_menu(test_data: dict[str, Any]) -> None:
    ctx = SessionContext(
        session_id=test_data["session_id"],
        restaurant_id=test_data["restaurant_id"],
        table_number=4,
        customer_id=test_data["customer_id"],
        character="neko",
    )

    res, is_mut, updated = await execute_tool_call(
        name="search_menu",
        args={"query": "Ramen"},
        session=ctx,
    )
    assert res["ok"] is True
    assert is_mut is False
    assert updated is None
    assert res["count"] == 2


@pytest.mark.asyncio
async def test_execute_tool_call_unknown_tool(test_data: dict[str, Any]) -> None:
    ctx = SessionContext(
        session_id=test_data["session_id"],
        restaurant_id=test_data["restaurant_id"],
        table_number=4,
        customer_id=test_data["customer_id"],
        character="neko",
    )

    res, is_mut, updated = await execute_tool_call(
        name="hack_database",
        args={},
        session=ctx,
    )
    assert res["ok"] is False
    assert res["error"] == "unknown_tool"


# ── 4. Orchestrator Stream & Persistence ──────────────────────────────────────

@pytest.mark.asyncio
async def test_stream_orchestrator_chat_missing_api_key(
    test_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    get_settings.cache_clear()

    events = []
    async for chunk in stream_orchestrator_chat(
        session_id=test_data["session_id"],
        restaurant_id=test_data["restaurant_id"],
        table_number=4,
        customer_id=test_data["customer_id"],
        character="neko",
        user_message="Hello!",
    ):
        events.append(chunk)

    combined = "".join(events)
    assert "event: error" in combined
    assert "nvidia_key_missing" in combined


@pytest.mark.asyncio
@respx.mock
async def test_scripted_end_to_end_conversation(
    test_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """DoD Requirement: End-to-end scripted conversation with tool execution.

    Flow:
      Turn 1: Search menu -> LLM calls search_menu -> responds with options.
      Turn 2: Add item -> LLM calls add_item -> emits draft event -> responds.
      Turn 3: Change quantity -> LLM calls set_quantity -> emits draft event.
      Turn 4: Ask status -> LLM calls get_order_status -> responds with status.
    """
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-dummy-key")
    get_settings.cache_clear()

    cfg = get_settings()
    sid = test_data["session_id"]
    rid = test_data["restaurant_id"]
    cid = test_data["customer_id"]

    # ── Turn 1: Search Menu ──
    # Mock NVIDIA response 1: calls search_menu tool
    respx.post(cfg.nvidia_endpoint).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_search_1",
                                        "type": "function",
                                        "function": {
                                            "name": "search_menu",
                                            "arguments": json.dumps({"query": "Ramen"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            ),
            # Model receives tool result and provides final text
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Nya~ We have Chicken Ramen (₹350) and Spicy Tonkotsu (₹420)!",
                            }
                        }
                    ]
                },
            ),
        ]
    )

    t1_events = []
    async for chunk in stream_orchestrator_chat(
        session_id=sid,
        restaurant_id=rid,
        table_number=4,
        customer_id=cid,
        character="neko",
        user_message="What ramen do you have?",
    ):
        t1_events.append(chunk)

    t1_combined = "".join(t1_events)
    assert "event: token" in t1_combined
    assert "event: done" in t1_combined
    assert "Chicken Ramen" in t1_combined

    # ── Turn 2: Add Item ──
    requests_before_cart_edit = len(respx.calls)
    respx.post(cfg.nvidia_endpoint).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_add_1",
                                        "type": "function",
                                        "function": {
                                            "name": "add_item",
                                            "arguments": json.dumps({"name": "Chicken Ramen", "qty": 2}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "I have added 2 Chicken Ramen to your draft order! Please confirm when ready.",
                            }
                        }
                    ]
                },
            ),
        ]
    )

    t2_events = []
    async for chunk in stream_orchestrator_chat(
        session_id=sid,
        restaurant_id=rid,
        table_number=4,
        customer_id=cid,
        character="neko",
        user_message="Add 2 Chicken Ramen, extra hot",
    ):
        t2_events.append(chunk)

    t2_combined = "".join(t2_events)
    assert "event: draft" in t2_combined
    assert "Chicken Ramen" in t2_combined
    assert "Your cart has 2" in t2_combined
    assert len(respx.calls) == requests_before_cart_edit + 1

    # Verify draft in DB
    draft = get_current_draft(sid, rid)
    assert len(draft.items) == 1
    assert draft.items[0].qty == 2

    # ── Turn 3: Change Quantity ──
    respx.post(cfg.nvidia_endpoint).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_qty_1",
                                        "type": "function",
                                        "function": {
                                            "name": "set_quantity",
                                            "arguments": json.dumps({"name": "Chicken Ramen", "qty": 1}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Updated! Chicken Ramen quantity is now set to 1.",
                            }
                        }
                    ]
                },
            ),
        ]
    )

    t3_events = []
    async for chunk in stream_orchestrator_chat(
        session_id=sid,
        restaurant_id=rid,
        table_number=4,
        customer_id=cid,
        character="neko",
        user_message="Could you change my Chicken Ramen quantity to 1?",
    ):
        t3_events.append(chunk)

    t3_combined = "".join(t3_events)
    assert "event: draft" in t3_combined
    draft = get_current_draft(sid, rid)
    assert draft.items[0].qty == 1

    # ── Turn 4: Check Order Status ──
    respx.post(cfg.nvidia_endpoint).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_status_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_order_status",
                                            "arguments": json.dumps({}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "You haven't confirmed your order yet! Press the Confirm button on your screen.",
                            }
                        }
                    ]
                },
            ),
        ]
    )

    t4_events = []
    async for chunk in stream_orchestrator_chat(
        session_id=sid,
        restaurant_id=rid,
        table_number=4,
        customer_id=cid,
        character="neko",
        user_message="What is my order status?",
    ):
        t4_events.append(chunk)

    t4_combined = "".join(t4_events)
    assert "event: done" in t4_combined
    assert "Confirm button" in t4_combined

    # ── Verify Conversation Persistence ──
    msgs = load_messages(session_id=sid, restaurant_id=rid, limit=50)
    assert len(msgs) >= 8  # 4 user turns + tool turns + assistant turns
    user_msgs = [m for m in msgs if m.role == "user"]
    assert len(user_msgs) == 4
    tool_msgs = [m for m in msgs if m.role == "tool"]
    assert len(tool_msgs) >= 4
    assistant_msgs = [m for m in msgs if m.role == "assistant"]
    assert len(assistant_msgs) == 4


@pytest.mark.asyncio
async def test_exact_hinglish_order_updates_cart_without_model(
    test_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    get_settings.cache_clear()
    sid, rid = test_data["session_id"], test_data["restaurant_id"]
    events = [event async for event in stream_orchestrator_chat(
        session_id=sid, restaurant_id=rid,
        table_number=4, customer_id=None, character="neko",
        user_message="Bhai do Chicken Ramen laga do",
    )]
    assert "event: draft" in "".join(events)
    assert "Your cart has 2" in "".join(events)
    draft = get_current_draft(sid, rid)
    assert [(item.name, item.qty) for item in draft.items] == [("Chicken Ramen", 2)]

    events = [event async for event in stream_orchestrator_chat(
        session_id=sid, restaurant_id=rid,
        table_number=4, customer_id=None, character="neko",
        user_message="2 Chicken Ramen?",
    )]
    assert "event: draft" not in "".join(events)
    assert get_current_draft(sid, rid).items[0].qty == 2


@pytest.mark.asyncio
async def test_explicit_confirmation_does_not_call_model(
    test_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    get_settings.cache_clear()
    events = [event async for event in stream_orchestrator_chat(
        session_id=test_data["session_id"], restaurant_id=test_data["restaurant_id"],
        table_number=4, customer_id=None, character="neko",
        user_message="Yes please place and confirm the order right now",
    )]
    assert "event: done" in "".join(events)
    assert "Tap Confirm Order" in "".join(events)
    assert "event: draft" not in "".join(events)


@pytest.mark.asyncio
async def test_verified_showcase_answers_and_multi_item_cart(
    test_data: dict[str, Any], fake_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    get_settings.cache_clear()
    sid, rid = test_data["session_id"], test_data["restaurant_id"]
    fake_db.seed("menu_items", [
        {
            "id": str(uuid4()), "restaurant_id": str(rid), "name": name, "category": category, "price": price,
            "is_veg": True, "is_spicy": name == "Chilli Bites", "is_available": True,
        }
        for name, category, price in (
            ("Butter Naan", "Breads", 50), ("Garlic Naan", "Breads", 60), ("Mix Veg Curry", "Main Course", 180),
            ("Fresh Lime Soda", "Beverages", 60), ("Mango Lassi", "Beverages", 80),
            ("Veg Sandwich", "Starters", 90), ("Chilli Bites", "Starters", 70), ("Kheer", "Desserts", 70),
        )
    ])

    async def ask(question: str) -> str:
        frames = [frame async for frame in stream_orchestrator_chat(
            session_id=sid, restaurant_id=rid, table_number=4, customer_id=None,
            character="doraemon", user_message=question,
        )]
        return "\n".join(
            frame.splitlines()[0] + " " + json.dumps(json.loads(frame.splitlines()[1][6:]), ensure_ascii=False)
            for frame in frames
        )

    greeting = await ask("Hi, Doraemon!")
    assert "Namaste, dost!" in greeting and "event: draft" not in greeting
    assert "Main ekdum badhiya hoon" in await ask("Kaise ho?")
    assert "I’m doing great" in await ask("How are you?")
    assert "Enjoy your meal." in await ask("Thanks, Doraemon!")
    assert "Batao" in await ask("Hinglish mein bolo")
    assert "Khaane ka maza lo" in await ask("Thanks!")
    assert "Of course!" in await ask("Can you speak to me in English?")
    deciding = await ask("Can you help me choose?")
    assert "snack or a full meal" in deciding and "event: draft" not in deciding
    assert "Kuch halka chahiye ya poora meal?" in await ask("Kya khaun?")
    snack_hinglish = await ask("Kuch halka aur mild chahiye")
    assert "Veg Sandwich (₹90.00) try kar sakte ho" in snack_hinglish and "Chilli Bites" not in snack_hinglish
    snack = await ask("Mild and vegetarian, please. Just a light snack.")
    assert "Veg Sandwich at ₹90.00" in snack and "Chilli Bites" not in snack and "event: draft" not in snack
    dessert = await ask("I’m in the mood for something sweet.")
    assert "Kheer at ₹70.00" in dessert and "event: draft" not in dessert
    dessert_hinglish = await ask("Kuch meetha?")
    assert "Kheer (₹70.00)" in dessert_hinglish and "try kar sakte ho" in dessert_hinglish
    assert "Mango Lassi ka price ₹80.00 hai" in await ask("Mango Lassi kitne ki hai?")
    thanks = await ask("Thanks Doraemon!")
    assert "Khaane ka maza lo" in thanks and "event: draft" not in thanks

    recommendation = await ask(
        "Choose one main and one drink from Mix Veg Curry, Mango Lassi, and Fresh Lime Soda. Keep the total at or below ₹250."
    )
    assert "event: draft" not in recommendation
    assert "Mix Veg Curry" in recommendation and "Fresh Lime Soda" in recommendation and "₹240.00" in recommendation
    assert "Try Mix Veg Curry" in recommendation

    comparison = await ask(
        "Which combination is under ₹250: Mix Veg Curry with Fresh Lime Soda, or Mix Veg Curry with Mango Lassi?"
    )
    assert "₹240.00 (within budget)" in comparison and "₹260.00 (outside your budget)" in comparison
    price = await ask("How much would 2 Butter Naan and 1 Mango Lassi cost? This is a price question only.")
    assert "Total ₹180.00" in price
    assert "event: draft" not in price
    price_only = await ask("Do not add Mango Lassi. Just tell me its price.")
    assert "Mango Lassi is ₹80.00" in price_only and "event: draft" not in price_only
    assert "₹80.00" in await ask("What does the Mangoo Lasi cost?")
    unavailable = await ask("Do you serve Dragon Volcano Pizza? If not, recommend something real.")
    assert "couldn’t find dragon volcano pizza" in unavailable
    allergy = await ask("Is Mango Lassi safe for a peanut allergy?")
    assert "Please ask staff" in allergy

    edits = await ask("Add 2 Butter Naan and 1 Mango Lassi to my cart.")
    assert "event: draft" in edits
    assert [(item.name, item.qty) for item in get_current_draft(sid, rid).items] == [
        ("Butter Naan", 2), ("Mango Lassi", 1),
    ]
    assert "Total ₹180.00" in edits

    ambiguous = await ask("Add one naan to the cart.")
    assert "Which would you like" in ambiguous and "Garlic Naan" in ambiguous
    unknown = await ask("Add 2 Butter Naan and 1 Dragon Volcano Pizza to my cart.")
    assert "Your cart is unchanged" in unknown and "event: draft" not in unknown
    assert get_current_draft(sid, rid).items[0].qty == 2

    conflicting_note = await ask("Add one more Butter Naan with extra butter.")
    assert "one kitchen note for all portions" in conflicting_note and "event: draft" not in conflicting_note
    assert get_current_draft(sid, rid).items[0].qty == 2
    assert "event: draft" in await ask("Add one Garlic Naan with no butter.")
    second_note = await ask("Add one more Garlic Naan with extra butter.")
    assert "one kitchen note for all portions" in second_note and "event: draft" not in second_note
    naan = next(item for item in get_current_draft(sid, rid).items if item.name == "Garlic Naan")
    assert naan.qty == 1 and naan.instructions == "no butter"

    edits = await ask("Ek Mango Lassi laga do")
    assert "Cart mein" in edits and "2 × Mango Lassi" in edits and "event: draft" in edits
    confirmation = await ask("Mera order confirm kar do")
    assert "Screen par Confirm Order tap karo" in confirmation and "event: draft" not in confirmation


@pytest.mark.asyncio
@respx.mock
async def test_read_only_model_cannot_mutate_and_unverified_claim_never_becomes_reply(
    test_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    monkeypatch.setenv("NIM_STREAM", "false")
    get_settings.cache_clear()
    sid, rid = test_data["session_id"], test_data["restaurant_id"]
    route = respx.post(get_settings().nvidia_endpoint).mock(side_effect=[
        httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{
            "id": "call_add", "type": "function",
            "function": {"name": "add_item", "arguments": '{"name":"Chicken Ramen","qty":2}'},
        }]}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": "Your cart has 2 Chicken Ramen now."}}]}),
    ])

    async def ask(question: str) -> str:
        return "".join([frame async for frame in stream_orchestrator_chat(
            session_id=sid, restaurant_id=rid, table_number=4, customer_id=None,
            character="doraemon", user_message=question,
        )])

    reply = await ask("Would you pick something tasty for dinner?")
    assert "Your cart is unchanged" in reply and "event: draft" not in reply
    payload = json.loads(route.calls[0].request.content)
    assert "add_item" not in {tool["function"]["name"] for tool in payload["tools"]}
    assert "YOU ARE: Doraemon" in payload["messages"][0]["content"]
    assert "22nd-century robot cat" in payload["messages"][0]["content"]
    assert "REPLY LANGUAGE FOR THIS TURN: English" in payload["messages"][0]["content"]
    assert payload["messages"][-1]["content"].startswith("Reply in English.\n\nGuest message: ")

    reply = await ask("Add the usual to my cart.")
    assert "Your cart is unchanged" in reply and "2 Chicken Ramen" not in reply
    assert not get_current_draft(sid, rid).items


# ── 5. REST API SSE Route ─────────────────────────────────────────────────────

def test_rest_chat_endpoint_sse(test_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(app)
    sid = test_data["session_id"]

    # When key is missing, SSE returns stream with error event
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    get_settings.cache_clear()

    token = issue_token(sid)
    resp = client.post(
        f"/sessions/{sid}/chat",
        json={"message": "Could you tell me about the menu?"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert "nvidia_key_missing" in resp.text


def test_rest_chat_endpoint_invalid_session() -> None:
    client = TestClient(app)
    bad_sid = uuid4()
    resp = client.post(
        f"/sessions/{bad_sid}/chat",
        json={"message": "Hello"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_execute_tool_call_get_order_history(
    test_data: dict[str, Any],
    fake_db: Any,
) -> None:
    rid = test_data["restaurant_id"]
    cid = test_data["customer_id"]
    sid = test_data["session_id"]

    # Seed two previous orders for this customer
    older_id = str(uuid4())
    newer_id = str(uuid4())
    t_old = (datetime.now(UTC) - timedelta(days=5)).isoformat()
    t_new = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    fake_db.seed(
        "orders",
        [
            {
                "id": older_id,
                "restaurant_id": str(rid),
                "customer_id": str(cid),
                "table_number": 2,
                "items": [{"name": "Chicken Ramen", "qty": 1, "price": 350.0, "instructions": ""}],
                "total_amount": 350.0,
                "status": "billed",
                "created_at": t_old,
            },
            {
                "id": newer_id,
                "restaurant_id": str(rid),
                "customer_id": str(cid),
                "table_number": 4,
                "items": [
                    {"name": "Spicy Tonkotsu", "qty": 2, "price": 420.0, "instructions": "extra hot"},
                    {"name": "Matcha Ice Cream", "qty": 1, "price": 180.0, "instructions": ""},
                ],
                "total_amount": 1020.0,
                "status": "billed",
                "created_at": t_new,
            },
        ],
    )

    ctx = SessionContext(
        session_id=sid,
        restaurant_id=rid,
        table_number=4,
        customer_id=cid,
        character="neko",
    )
    res, is_mut, updated = await execute_tool_call(
        name="get_order_history",
        args={"limit": 5},
        session=ctx,
    )
    assert is_mut is False
    assert updated is None
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["orders"][0]["order_id"] == newer_id
    assert res["orders"][0]["total_amount"] == 1020.0
    assert res["orders"][0]["items"][0]["name"] == "Spicy Tonkotsu"
    assert res["orders"][1]["order_id"] == older_id

    # Guest session returns empty history cleanly
    guest_ctx = SessionContext(
        session_id=sid,
        restaurant_id=rid,
        table_number=4,
        customer_id=None,
        character="neko",
    )
    guest_res, _, _ = await execute_tool_call(
        name="get_order_history",
        args={},
        session=guest_ctx,
    )
    assert guest_res["ok"] is True
    assert guest_res["count"] == 0
    assert guest_res["orders"] == []
