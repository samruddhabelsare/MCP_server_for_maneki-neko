"""AI Orchestrator — latency-optimised, true SSE streaming.

Phases implemented:
  Phase 0: Structured timing logs (logger 'maneki.timing'), DEBUG_TIMING done event.
  Phase 1: Shared long-lived httpx.AsyncClient; true SSE from NIM (stream=True);
           delta.tool_calls accumulation; real token forwarding; retry before first byte.
  Phase 2: asyncio.to_thread for sync DB calls; concurrent setup with asyncio.gather;
           concurrent tool execution with per-session Lock; draft events after each mutation.
  Phase 3: Warm menu + categories from cache; profile from cache; compact menu in prompt.
  Phase 5: build_system_prompt receives menu_items for compact snapshot.
  Security: HMAC session tokens; asyncio.create_task fire-and-forget for DB writes.
  Resilience: pybreaker circuit breaker around NIM; per-IP slowapi rate limit on chat.

SSE contract (unchanged):
  event: token  {"token": "..."}
  event: draft  {"draft": {...}}
  event: done   {"message": "..."}   (+ "timing": {...} if DEBUG_TIMING=true)
  event: error  {"ok": false, "error": "...", "message": "..."}
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx

from maneki.circuit_breaker import AsyncCircuitBreaker, CircuitBreakerError
from maneki.config import get_settings
from maneki.errors import ManekiError, ValidationError
from maneki.models import Message, SessionContext
from maneki.services.cart_intent import (
    allowed_cart_tools,
    catalog_adds,
    exact_catalog_match,
    find_cart_intent,
    is_item_list,
)
from maneki.services.conversations import (
    ReplyTurn,
    load_messages,
    save_message,
    save_messages,
    save_reply_turn,
)
from maneki.services.customers import get_customer_context as svc_get_customer_context
from maneki.services.drafts import (
    add_item as svc_add_item,
)
from maneki.services.drafts import (
    clear_draft as svc_clear_draft,
)
from maneki.services.drafts import (
    find_open_draft,
    format_draft,
    get_current_draft,
)
from maneki.services.drafts import (
    remove_item as svc_remove_item,
)
from maneki.services.drafts import (
    set_quantity as svc_set_quantity,
)
from maneki.services.menu import (
    get_menu_item as svc_get_menu_item,
)
from maneki.services.menu import load_menu
from maneki.services.menu import (
    search_menu as svc_search_menu,
)
from maneki.services.orders import get_customer_order_history, get_latest_active_order
from maneki.services.personas import (
    WaiterLanguage,
    build_system_prompt,
    doraemon_conversation,
    doraemon_language,
    get_persona,
)
from maneki.services.recommend import recommend_dishes as svc_recommend_dishes
from maneki.services.waiter_menu import grounded_menu_reply, is_grounded_menu_request

logger = logging.getLogger("maneki.orchestrator")
timing_logger = logging.getLogger("maneki.timing")

MAX_TOOL_ITERATIONS = 5

CONFIRM_ONLY = re.compile(
    r"(?:(?:(?:yes|okay|ok|please)\s+)*(?:confirm|place|submit|send)(?: and (?:confirm|place))?\s+"
    r"(?:(?:my|the|our|this)\s+)?order(?:\s+to (?:the )?kitchen)?(?:\s+(?:please|now|right now))*"
    r"|(?:mera )?order (?:confirm|place|submit) kar do)[.!?]*",
    re.IGNORECASE,
)

# ── NIM circuit breaker ─────────────────────────────────────────────────────────────────
# Async-native circuit breaker for streaming calls.
# Trips after 5 consecutive NIM failures; stays open for 60 s.
# When open, requests fail immediately instead of waiting the full 60 s timeout.
_nim_breaker = AsyncCircuitBreaker(
    fail_max=5,
    reset_timeout=60.0,
    name="nim",
)

# Strong references to in-flight background tasks to prevent garbage collection mid-flight.
_background_tasks: set[asyncio.Task[Any]] = set()

# Pending message writes per session.
# If a fast follow-up turn arrives, it awaits any pending write from the prior turn
# before loading past messages, ensuring complete history.
_pending_session_writes: dict[UUID, asyncio.Task[Any]] = {}


def _track_task(task: asyncio.Task[Any]) -> asyncio.Task[Any]:
    _background_tasks.add(task)

    def _done_cb(t: asyncio.Task[Any]) -> None:
        _background_tasks.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc:
                logger.error("Background task failed: %r", exc, exc_info=exc)

    task.add_done_callback(_done_cb)
    return task

# Per-session asyncio.Lock registry (Phase 2).
# Mutations on the same session draft are serialized; dict is cleaned lazily.
_session_locks: dict[str, asyncio.Lock] = {}


def _get_session_lock(session_id: str) -> asyncio.Lock:
    if session_id not in _session_locks:
        _session_locks[session_id] = asyncio.Lock()
    return _session_locks[session_id]


# ── Customer MCP Tools in OpenAI Function Calling Format ─────────────────────

CUSTOMER_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_customer_context",
            "description": "Retrieve customer profile, dining history, preferences, and top favorite dishes for this session.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_menu",
            "description": "Search available menu items by keyword, category, dietary preference (veg_only), spice level, or max price.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search keyword or dish name.",
                    },
                    "category": {
                        "type": "string",
                        "description": "Category name filter (e.g. Ramen, Beverages, Desserts).",
                    },
                    "veg_only": {
                        "type": "boolean",
                        "description": "Filter strictly for vegetarian dishes.",
                    },
                    "spicy": {
                        "type": "boolean",
                        "description": "Filter strictly for spicy (true) or non-spicy (false) dishes.",
                    },
                    "max_price": {
                        "type": "number",
                        "description": "Maximum price limit in rupees.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of items to return (default 10).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_menu_item",
            "description": "Look up a single menu item by name with exact, prefix, or contains matching. Returns item details or ambiguous candidate names.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name or candidate phrase of the menu item.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_order",
            "description": "Get the current draft order (cart) for this session, showing all items, quantities, prices, and subtotal.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_item",
            "description": "Add an item to the session draft order. Increases quantity if already present. Validates availability and price from the database.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name of the dish to add.",
                    },
                    "qty": {
                        "type": "integer",
                        "description": "Exact number of portions to add (must be at least 1).",
                    },
                    "instructions": {
                        "type": "string",
                        "description": "Special preparation instructions or dietary requests (e.g. 'extra spicy', 'no onions'). Max 200 chars.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_item",
            "description": "Remove an item line completely from the customer's draft order.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name of the dish to remove.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_quantity",
            "description": "Set the absolute quantity of an item in the draft order. Setting qty=0 removes the item completely.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name of the dish to update.",
                    },
                    "qty": {
                        "type": "integer",
                        "description": "Absolute quantity (0 removes the item).",
                    },
                },
                "required": ["name", "qty"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clear_order",
            "description": "Empty the entire draft order cart.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_status",
            "description": "Check the status of the latest non-billed order placed for this session (e.g. pending, preparing, ready, delivered).",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_history",
            "description": "Retrieve the customer's previous/past orders for this restaurant (most recent first), including items, quantities, prices, total amount, status, and timestamps. Use this when the customer asks about their previous order, past orders, order history, or what they ordered last time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of past orders to return (1-10, default 5).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recommend_dishes",
            "description": "Get personalized dish recommendations ranked by customer history, preferences, and popularity, with reasons.",
            "parameters": {
                "type": "object",
                "properties": {
                    "veg_only": {
                        "type": "boolean",
                        "description": "Recommend only vegetarian options.",
                    },
                    "exclude_spicy": {
                        "type": "boolean",
                        "description": "Exclude spicy dishes from recommendations.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max recommendations to return (default 6).",
                    },
                },
            },
        },
    },
]

DRAFT_MUTATING_TOOLS = {"add_item", "remove_item", "set_quantity", "clear_order"}
UNVERIFIED_CART_CLAIM = re.compile(
    r"\b(?:i(?:'ve| have)? (?:just )?(?:added|removed|updated|cleared)|(?:has been|is now) (?:added|removed|updated)"
    r"|(?:add|remove|update|clear) (?:kar diya|kar di|kar diye|ho gaya|ho gayi|ho gaye))\b",
    re.IGNORECASE,
)


# ── Tool Execution Service ────────────────────────────────────────────────────

async def execute_tool_call(
    name: str,
    args: dict[str, Any],
    session: SessionContext,
    draft_id: UUID | None = None,
) -> tuple[dict[str, Any], bool, dict[str, Any] | None]:
    """Execute a customer MCP tool with strict session binding and timeout.

    Phase 2: Sync DB calls wrapped in asyncio.to_thread.
    Draft-mutating tools hold the per-session Lock while running.

    Returns:
        (result_data, is_draft_mutating, updated_draft_dict_or_None)
    """
    is_mutation = name in DRAFT_MUTATING_TOOLS
    session_lock = _get_session_lock(str(session.session_id)) if is_mutation else None

    def validated_quantity(minimum: int, default: int | None = None) -> int:
        qty = args.get("qty", default)
        if type(qty) is not int or qty < minimum:
            raise ValidationError("Please specify a whole-number quantity.")
        return qty

    def _sync_exec() -> dict[str, Any]:
        nonlocal is_mutation
        updated_draft_holder: list[dict[str, Any] | None] = [None]

        try:
            if name == "get_customer_context":
                return {"ok": True, **svc_get_customer_context(session)}

            elif name == "search_menu":
                q = args.get("query")
                if q:
                    q = str(q)[:100]
                items = svc_search_menu(
                    restaurant_id=session.restaurant_id,
                    query=q,
                    category=args.get("category"),
                    veg_only=bool(args.get("veg_only", False)),
                    spicy=args.get("spicy"),
                    max_price=float(args["max_price"]) if args.get("max_price") is not None else None,
                    limit=int(args.get("limit", 10)),
                )
                return {
                    "ok": True,
                    "count": len(items),
                    "items": [i.model_dump() for i in items],
                }

            elif name == "get_menu_item":
                item_name = str(args.get("name", ""))
                from maneki.errors import AmbiguousItemError, ItemNotFoundError  # noqa: PLC0415
                try:
                    item = svc_get_menu_item(restaurant_id=session.restaurant_id, name=item_name)
                    return {"ok": True, "status": "found", "item": item.model_dump()}
                except AmbiguousItemError as exc:
                    return {
                        "ok": True,
                        "status": "ambiguous",
                        "candidates": list(exc.candidates),
                        "message": f"Multiple items match '{item_name}'. Please specify which one.",
                    }
                except ItemNotFoundError:
                    return {
                        "ok": False,
                        "status": "not_found",
                        "error": "not_found",
                        "message": f"'{item_name}' was not found on the menu.",
                    }

            elif name == "get_current_order":
                draft = get_current_draft(
                    session_id=session.session_id,
                    restaurant_id=session.restaurant_id,
                )
                formatted = format_draft(draft)
                return {"ok": True, "draft": formatted}

            elif name == "add_item":
                item_name = str(args.get("name", ""))
                instructions = str(args.get("instructions", "")).strip()[:200]
                if instructions:
                    snapshot = (
                        find_open_draft(session.session_id, session.restaurant_id, draft_id)
                        if draft_id is not None else get_current_draft(session.session_id, session.restaurant_id)
                    )
                    if snapshot is not None and any(
                        item.name.casefold() == item_name.casefold()
                        and item.instructions.strip().casefold() != instructions.casefold()
                        for item in snapshot.items
                    ):
                        return {
                            "ok": False,
                            "error": "conflicting_prep_note",
                            "message": (
                                f"The cart keeps one kitchen note for all portions of {item_name}. "
                                "I left it unchanged. You can edit the note in the cart or ask staff for separate preparation."
                            ),
                        }
                added_draft = svc_add_item(
                    session_id=session.session_id,
                    restaurant_id=session.restaurant_id,
                    name=item_name,
                    qty=validated_quantity(1, default=1),
                    instructions=instructions,
                    draft_id=draft_id,
                )
                formatted = format_draft(added_draft)
                updated_draft_holder[0] = formatted
                return {
                    "ok": True,
                    "message": "Added to draft order.",
                    "draft": formatted,
                }

            elif name == "remove_item":
                draft = svc_remove_item(
                    session_id=session.session_id,
                    restaurant_id=session.restaurant_id,
                    name=str(args.get("name", "")),
                    draft_id=draft_id,
                )
                formatted = format_draft(draft)
                updated_draft_holder[0] = formatted
                return {
                    "ok": True,
                    "message": "Removed from draft order.",
                    "draft": formatted,
                }

            elif name == "set_quantity":
                draft = svc_set_quantity(
                    session_id=session.session_id,
                    restaurant_id=session.restaurant_id,
                    name=str(args.get("name", "")),
                    qty=validated_quantity(0),
                    draft_id=draft_id,
                )
                formatted = format_draft(draft)
                updated_draft_holder[0] = formatted
                return {
                    "ok": True,
                    "message": "Updated quantity.",
                    "draft": formatted,
                }

            elif name == "clear_order":
                draft = svc_clear_draft(
                    session_id=session.session_id,
                    restaurant_id=session.restaurant_id,
                    draft_id=draft_id,
                )
                formatted = format_draft(draft)
                updated_draft_holder[0] = formatted
                return {
                    "ok": True,
                    "message": "Draft order cleared.",
                    "draft": formatted,
                }

            elif name == "get_order_status":
                order = get_latest_active_order(
                    session_id=session.session_id,
                )
                if order is None:
                    return {"ok": True, "order": None, "message": "No active order found."}
                return {
                    "ok": True,
                    "order_id": str(order.id),
                    "status": order.status,
                    "table_number": order.table_number,
                    "items": [it.model_dump() for it in order.items],
                    "total_amount": order.total_amount,
                }

            elif name == "get_order_history":
                history = get_customer_order_history(
                    customer_id=session.customer_id,
                    restaurant_id=session.restaurant_id,
                    limit=int(args.get("limit", 5)),
                )
                # Inject a formatting reminder directly in the tool result so
                # the LLM always uses plain spoken language — no Markdown ever.
                return {
                    "ok": True,
                    "_format_instruction": (
                        "IMPORTANT: Summarise these orders in plain spoken words only. "
                        "NO ** bold, NO bullet points, NO Markdown, NO raw JSON. "
                        "Example: 'Aapka pichla order 20 Nov ko tha: 1 Ramen aur 2 Gyoza, total Rs. 650.' "
                        "Keep it to 1-3 natural sentences."
                    ),
                    **history,
                }

            elif name == "recommend_dishes":
                recs = svc_recommend_dishes(
                    restaurant_id=session.restaurant_id,
                    customer_id=session.customer_id,
                    veg_only=bool(args.get("veg_only", False)),
                    exclude_spicy=bool(args.get("exclude_spicy", False)),
                    limit=int(args.get("limit", 6)),
                )
                return {
                    "ok": True,
                    "count": len(recs),
                    "recommendations": [r.model_dump() for r in recs],
                }

            else:
                return {
                    "ok": False,
                    "error": "unknown_tool",
                    "message": f"Tool '{name}' is not recognized.",
                }

        except ManekiError as exc:
            return exc.to_dict()
        except Exception:
            logger.exception("Unexpected error in tool %s", name)
            return {"ok": False, "error": "internal_error", "message": "I couldn’t verify that action. Please check your cart."}

    # Run with lock (mutations) and timeout
    async def _run() -> tuple[dict[str, Any], dict[str, Any] | None]:
        result = await asyncio.to_thread(_sync_exec)
        updated_draft = result.get("draft") if name in DRAFT_MUTATING_TOOLS and result.get("ok") else None
        return result, updated_draft

    timeout_s = get_settings().tool_timeout_s
    try:
        if session_lock is not None:
            async def run_mutation() -> tuple[dict[str, Any], dict[str, Any] | None]:
                async with session_lock:
                    return await _run()

            # The database thread cannot be cancelled safely. Keep its lock until
            # it completes, even if the guest disconnects, and report only its result.
            result, updated_draft = await asyncio.shield(_track_task(asyncio.create_task(run_mutation())))
        else:
            result, updated_draft = await asyncio.wait_for(_run(), timeout=timeout_s)
    except TimeoutError:
        result = {
            "ok": False,
            "error": "tool_timeout",
            "message": "That check took too long. Please try again.",
        }
        updated_draft = None

    return result, is_mutation, updated_draft


# ── NIM Streaming Parser ──────────────────────────────────────────────────────

async def _stream_nim(
    client: httpx.AsyncClient,
    payload: dict[str, Any],
    headers: dict[str, str],
    nvidia_endpoint: str,
) -> AsyncGenerator[tuple[str, list[dict[str, Any]] | None], None]:
    """Stream from NIM and yield (text_delta, tool_calls_or_None) pairs.

    tool_calls_or_None is only set once, when the [DONE] sentinel arrives
    and tool_call chunks have been accumulated.

    Yields:
        ("text", None)         — for each text token chunk
        ("", tool_calls_list)  — once when tool calls complete (may be empty list)
    """
    # Accumulate partial tool_call arguments by index
    tool_call_acc: dict[int, dict[str, Any]] = {}
    raw_body_lines: list[str] = []
    got_sse_line = False

    done_sent = False

    async with client.stream("POST", nvidia_endpoint, json=payload, headers=headers) as resp:
        resp.raise_for_status()
        async for raw_line in resp.aiter_lines():
            line = raw_line.strip()
            raw_body_lines.append(line)
            if not line or not line.startswith("data:"):
                continue
            got_sse_line = True
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                done_sent = True
                # Reconstruct tool_calls from accumulated chunks
                if tool_call_acc:
                    tool_calls: list[dict[str, Any]] = []
                    for idx in sorted(tool_call_acc.keys()):
                        tc = tool_call_acc[idx]
                        # json.loads the accumulated arguments string
                        raw_args = tc.get("function", {}).get("arguments", "{}")
                        try:
                            tc["function"]["arguments"] = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        except Exception:
                            tc["function"]["arguments"] = None
                        tool_calls.append(tc)
                    yield "", tool_calls
                else:
                    yield "", []
                return

            try:
                chunk = json.loads(data_str)
            except Exception:
                continue

            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}

            # Text content
            content = delta.get("content")
            if content:
                yield content, None

            # Tool call deltas — accumulate by index
            delta_tcs = delta.get("tool_calls")
            if delta_tcs:
                for tc_delta in delta_tcs:
                    idx = tc_delta.get("index", 0)
                    if idx not in tool_call_acc:
                        tool_call_acc[idx] = {
                            "id": tc_delta.get("id", f"call_{idx}"),
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }
                    existing = tool_call_acc[idx]
                    fn = tc_delta.get("function") or {}
                    if fn.get("name"):
                        existing["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        existing["function"]["arguments"] += fn["arguments"]
                    if tc_delta.get("id"):
                        existing["id"] = tc_delta["id"]

    if got_sse_line and not done_sent:
        if tool_call_acc:
            tool_calls = []
            for idx in sorted(tool_call_acc.keys()):
                tc = tool_call_acc[idx]
                raw_args = tc.get("function", {}).get("arguments", "{}")
                try:
                    tc["function"]["arguments"] = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    tc["function"]["arguments"] = None
                tool_calls.append(tc)
            yield "", tool_calls
        else:
            yield "", []
        return

    # ── Fallback: non-streaming JSON response (test mocks / non-SSE servers) ──
    if not got_sse_line:
        # Re-join body and parse as plain JSON
        body_text = "\n".join(raw_body_lines).strip()
        try:
            data = json.loads(body_text)
            choices = data.get("choices") or []
            if choices:
                msg = choices[0].get("message") or {}
                content = msg.get("content") or ""
                raw_tool_calls = msg.get("tool_calls")
                if raw_tool_calls:
                    # Normalise arguments to dict
                    normalised: list[dict[str, Any]] = []
                    for tc in raw_tool_calls:
                        fn = tc.get("function", {})
                        raw_args = fn.get("arguments", "{}")
                        if isinstance(raw_args, str):
                            try:
                                fn["arguments"] = json.loads(raw_args)
                            except Exception:
                                fn["arguments"] = None
                        normalised.append(tc)
                    if content:
                        yield content, None
                    yield "", normalised
                else:
                    if content:
                        yield content, None
                    yield "", []
        except Exception:
            yield "", []


# ── AI Orchestrator Core ──────────────────────────────────────────────────────

async def stream_orchestrator_chat(
    session_id: UUID | str,
    restaurant_id: UUID | str,
    table_number: int,
    customer_id: UUID | str | None,
    character: str,
    user_message: str,
    draft_id: UUID | None = None,
    reply_turn: ReplyTurn | None = None,
) -> AsyncGenerator[str, None]:
    """Execute the AI waiter tool loop and stream SSE events to the browser.

    SSE Events:
      - event: cleared -> emitted before first token when inactivity wipes history
      - event: draft   -> when cart is modified (add/remove/qty/clear)
      - event: token   -> text chunks of the assistant response
      - event: done    -> final completed response
      - event: error   -> fatal errors or timeouts
    """
    t_start = time.monotonic()
    sid = UUID(str(session_id))
    rid = UUID(str(restaurant_id))
    cid = UUID(str(customer_id)) if customer_id else None
    cfg = get_settings()

    session_ctx = SessionContext(
        session_id=sid,
        restaurant_id=rid,
        table_number=table_number,
        customer_id=cid,
        character=character,
    )

    # Phase 0 timing accumulators
    timing: dict[str, Any] = {}
    tool_timings: list[dict[str, Any]] = []

    # ── 0. Await any pending message write from the prior turn for this session ──
    pending_prior = _pending_session_writes.get(sid)
    if pending_prior and not pending_prior.done():
        with contextlib.suppress(Exception):
            await pending_prior

    def start_user_write() -> asyncio.Task[Any]:
        task: asyncio.Task[Any]
        if reply_turn is None:
            task = asyncio.create_task(asyncio.to_thread(save_message, sid, rid, "user", user_message))
        else:
            task = asyncio.create_task(asyncio.to_thread(save_reply_turn, sid, rid, user_message, reply_turn.id))
            reply_turn.write = task
        _track_task(task)
        _pending_session_writes[sid] = task
        return task

    is_doraemon = get_persona(character).id == "doraemon"
    turn_language = doraemon_language(user_message) if is_doraemon else None
    language = turn_language
    history: list[Message] | None = None
    history_was_cleared = False

    async def load_history() -> list[Message]:
        nonlocal history, history_was_cleared
        if history is None:
            try:
                history = await asyncio.to_thread(
                    load_messages, sid, rid, cfg.history_messages, roles=("user", "assistant"),
                )
            except Exception:
                logger.warning("Could not load recent conversation", exc_info=True)
                history = []
            if cfg.inactivity_timeout_minutes > 0:
                last_ts = next((msg.created_at for msg in reversed(history) if msg.created_at), None)
                cutoff = datetime.now(UTC) - timedelta(minutes=cfg.inactivity_timeout_minutes)
                if last_ts is not None and (last_ts if last_ts.tzinfo else last_ts.replace(tzinfo=UTC)) < cutoff:
                    history = []
                    history_was_cleared = True
        return history

    def recent_language(past: list[Message]) -> WaiterLanguage:
        return next(
            (lang for msg in reversed(past) if msg.role == "user" and (lang := doraemon_language(msg.content))),
            "Hinglish",
        )

    async def prefers_hinglish() -> bool:
        nonlocal language
        if is_doraemon and language is None:
            language = recent_language(await load_history())
        return language == "Hinglish"

    local_reply = doraemon_conversation(user_message, language or "Hinglish") if is_doraemon else None
    local_draft: dict[str, Any] | None = None
    local_tools: list[tuple[str, dict[str, Any]]] = []
    menu_catalog = None
    permitted = allowed_cart_tools(user_message)
    route = "model"
    if local_reply is not None:
        if language is None and not await prefers_hinglish():
            local_reply = doraemon_conversation(user_message, "English")
        route = "persona_conversation"
    elif CONFIRM_ONLY.fullmatch(" ".join(user_message.split())):
        local_reply = (
            "Kitchen ko order bhejne ke liye ready ho? Screen par Confirm Order tap karo."
            if await prefers_hinglish()
            else "Tap Confirm Order on your screen when you’re ready to send your cart to the kitchen."
        )
        route = "confirm_guidance"
    elif permitted or is_grounded_menu_request(user_message):
        try:
            menu_catalog = await asyncio.to_thread(load_menu, rid)
        except Exception:
            logger.warning("Could not load menu for direct waiter routing", exc_info=True)
        if not permitted:
            local_reply = grounded_menu_reply(user_message, menu_catalog or [], hinglish=await prefers_hinglish())
            route = "verified_menu"

    if local_reply is None and permitted and menu_catalog is not None:
        edits = [("add_item", item) for item in catalog_adds(user_message, menu_catalog) or []]
        intent = find_cart_intent(user_message)
        if not edits and intent is not None:
            action, args = intent
            name = exact_catalog_match(args["name"], menu_catalog)
            if name is not None:
                edits.append((action, {**args, "name": name}))
            elif action == "add_item":
                variants = [item.name for item in menu_catalog if args["name"] in item.name.casefold()]
                if len(variants) > 1:
                    options = ", ".join(variants[:5])
                    local_reply = (
                        f"Inmein se kaunsa chahiye: {options}? Cart abhi jaisa tha waisa hi hai."
                        if await prefers_hinglish()
                        else f"Which would you like: {options}? I haven’t changed your cart."
                    )
                    route = "clarify_cart"

        if "add_item" in permitted and not edits and is_item_list(user_message):
            local_reply = (
                "Kuch items nahi mile. Menu tab se poore naam bata do. Cart abhi jaisa tha waisa hi hai."
                if await prefers_hinglish()
                else "I couldn’t match every item. Please use the full names from your Menu tab. Your cart is unchanged."
            )
            route = "clarify_cart"

        if edits:
            route = "exact_cart"
            errors = []
            for action, args in edits:
                result, _, updated_draft = await execute_tool_call(action, args, session_ctx, draft_id)
                local_tools.append((action, result))
                if updated_draft is None:
                    errors.append(result["message"])
                    break
                local_draft = updated_draft
                draft_id = UUID(updated_draft["draft_id"])
            if local_draft is not None:
                errors.append(_describe_cart(local_draft, hinglish=await prefers_hinglish()))
            local_reply = " ".join(errors)

    if local_reply is not None:
        started_write = start_user_write()
        if history_was_cleared:
            yield _format_sse("cleared", {"reason": "inactivity", "inactivity_timeout_minutes": cfg.inactivity_timeout_minutes})
        if local_draft is not None:
            yield _format_sse("draft", {"draft": local_draft})
        yield _format_sse("token", {"token": local_reply})
        elapsed = round((time.monotonic() - t_start) * 1000, 1)
        timing = {"route": route, "nim_rounds": 0, "total_ms": elapsed, "ttft_ms": elapsed}
        timing_logger.info(json.dumps({"session_id": str(sid), "restaurant_id": str(rid), **timing}))
        done = {"message": local_reply, "timing": timing} if cfg.debug_timing else {"message": local_reply}
        yield _format_sse("done", done)
        with contextlib.suppress(Exception):
            await started_write
            if local_tools:
                await asyncio.to_thread(save_messages, sid, rid, [
                    {"role": "tool", "tool_name": name, "content": json.dumps(result, ensure_ascii=False)}
                    for name, result in local_tools
                ])
            await asyncio.to_thread(save_message, sid, rid, "assistant", local_reply)
        return

    # ── 2. Check NVIDIA API key ──────────────────────────────────────────────
    if not cfg.nvidia_api_key:
        yield _format_sse("error", {
            "ok": False,
            "error": "nvidia_key_missing",
            "message": "NVIDIA_API_KEY is not configured on the server.",
        })
        with contextlib.suppress(Exception):
            await start_user_write()
        return

    # Check circuit breaker before proceeding with setup or inference
    if _nim_breaker.is_open():
        logger.error("NIM circuit breaker is OPEN — fast failing request")
        yield _format_sse("error", {
            "ok": False,
            "error": "llm_unavailable",
            "message": (
                "The AI assistant is temporarily unavailable. "
                "Your cart is safe — please use the order panel to review and confirm."
            ),
        })
        with contextlib.suppress(Exception):
            await start_user_write()
        return

    # ── 3. Concurrent setup: profile + menu + history ────────────────────────
    t_setup_start = time.monotonic()

    async def _load_profile() -> dict[str, Any]:
        try:
            return await asyncio.to_thread(svc_get_customer_context, session_ctx)
        except Exception:
            return {"guest": True, "name": "Guest"}

    async def _load_menu_items() -> list[Any]:
        if menu_catalog is not None:
            return menu_catalog
        try:
            return await asyncio.to_thread(load_menu, rid, False)
        except Exception:
            return []

    async def _load_draft_context() -> dict[str, Any] | None:
        if draft_id is None:
            return None
        try:
            draft = await asyncio.to_thread(find_open_draft, sid, rid, draft_id)
            return format_draft(draft) if draft is not None else None
        except Exception:
            logger.warning("Could not load current cart context", exc_info=True)
            return None

    async def _load_history_and_start_write() -> tuple[list[Message], asyncio.Task[Any]]:
        return await load_history(), start_user_write()

    cust_profile, menu_items, current_draft, history_and_write = await asyncio.gather(
        _load_profile(),
        _load_menu_items(),
        _load_draft_context(),
        _load_history_and_start_write(),
    )
    past_msgs, user_save_task = history_and_write
    cats = sorted({item.category for item in menu_items if item.category})

    setup_ms = round((time.monotonic() - t_setup_start) * 1000, 1)
    timing["setup_ms"] = setup_ms

    # ── 4. Build system prompt (Phase 5 compact menu) ─────────────────────────
    sys_prompt = build_system_prompt(
        character=character,
        customer_context=cust_profile,
        menu_categories=cats,
        table_number=table_number,
        menu_items=menu_items,
        restaurant_id=rid,
    )
    model_message = user_message
    hinglish = False
    if is_doraemon:
        model_language = turn_language or recent_language(past_msgs)
        hinglish = model_language == "Hinglish"
        if turn_language is not None:
            instruction = (
                "Use casual Roman-script Hinglish in every sentence."
                if hinglish else "Use natural English throughout, including the greeting and follow-up question."
            )
            sys_prompt = f"REPLY LANGUAGE FOR THIS TURN: {model_language}. {instruction}\n\n{sys_prompt}"
            model_message = f"Reply in {model_language}.\n\nGuest message: {user_message}"
        else:
            sys_prompt = (
                f"REPLY LANGUAGE FOR AN AMBIGUOUS TURN: {model_language}. "
                f"Match the latest guest message if it is clearly English or Hinglish.\n\n{sys_prompt}"
            )

    # ── 5. Build message chain ────────────────────────────────────────────────
    if current_draft is not None:
        cart_json = json.dumps({
            "items": [{key: item[key] for key in ("name", "qty", "price")} for item in current_draft["items"]],
            "total": current_draft["total"],
        }, ensure_ascii=False)
        sys_prompt += (
            "\nCURRENT CART DATA:\n"
            f"{cart_json}\nUse this as a starting point. Tool results take precedence."
        )
    messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
    messages.extend({"role": msg.role, "content": msg.content} for msg in past_msgs)
    messages.append({"role": "user", "content": model_message})

    # ── 5b. Emit 'cleared' SSE if history was wiped due to inactivity ────────
    # The UI should listen for this event and wipe the visible chat log so the
    # customer sees a fresh conversation (the current user message will follow).
    if history_was_cleared:
        yield _format_sse("cleared", {
            "reason": "inactivity",
            "inactivity_timeout_minutes": cfg.inactivity_timeout_minutes,
        })

    # ── 6. Get shared httpx client from app.state (Phase 1) ──────────────────
    # Import lazily to avoid circular dep at module level
    try:
        from maneki.main import app
        http_client: httpx.AsyncClient = app.state.http_client
    except Exception:
        # Fallback for tests that don't run lifespan
        http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=5.0),
            limits=httpx.Limits(max_keepalive_connections=20),
        )

    # ── 7. Tool-calling loop (max 5 iterations) ───────────────────────────────
    iteration = 0
    final_text_accumulated = ""
    previous_ended_with_space = True
    nim_rounds = 0
    ttft_ms: float | None = None
    tool_writes: list[asyncio.Task[Any]] = []
    visible_tools = [
        tool for tool in CUSTOMER_TOOLS
        if tool["function"]["name"] not in DRAFT_MUTATING_TOOLS or tool["function"]["name"] in permitted
    ]

    nim_headers = {
        "Authorization": f"Bearer {cfg.nvidia_api_key}",
        "Content-Type": "application/json",
    }

    while iteration < MAX_TOOL_ITERATIONS:
        iteration += 1
        nim_rounds += 1
        t_nim_start = time.monotonic()

        payload: dict[str, Any] = {
            "model": cfg.nvidia_model,
            "messages": messages,
            "tools": visible_tools,
            "tool_choice": "auto",
            "temperature": 0.2,
            "max_tokens": cfg.nim_max_tokens,
        }
        if "nemotron" in cfg.nvidia_model.lower():
            payload["chat_template_kwargs"] = {"thinking": False}

        # ── True SSE streaming from NIM (Phase 1) ────────────────────────────
        if cfg.nim_stream:
            payload["stream"] = True
            first_byte_received = False
            text_in_this_round = ""
            tool_calls_in_this_round: list[dict[str, Any]] = []

            for attempt in range(2):
                try:
                    # Check if circuit is open before beginning stream
                    _nim_breaker.check_gate()

                    async for text_delta, tool_calls in _stream_nim(
                        client=http_client,
                        payload=payload,
                        headers=nim_headers,
                        nvidia_endpoint=cfg.nvidia_endpoint,
                    ):
                        if not first_byte_received:
                            first_byte_received = True
                            nim_first_byte_ms = round((time.monotonic() - t_nim_start) * 1000, 1)
                            timing.setdefault("nim_first_byte_ms", nim_first_byte_ms)

                        if tool_calls is not None:
                            tool_calls_in_this_round = tool_calls
                            break

                        if text_delta:
                            if ttft_ms is None:
                                ttft_ms = round((time.monotonic() - t_start) * 1000, 1)
                                timing["ttft_ms"] = ttft_ms
                            if not permitted:
                                if not text_in_this_round and not previous_ended_with_space and not text_delta[0].isspace():
                                    yield _format_sse("token", {"token": " "})
                                previous_ended_with_space = text_delta[-1].isspace()
                                yield _format_sse("token", {"token": text_delta})
                            text_in_this_round += text_delta

                    # Success — close/reset circuit breaker on clean stream completion
                    _nim_breaker.record_success()
                    break

                except CircuitBreakerError:
                    # Circuit breaker is OPEN — fast fail without upstream call
                    logger.error("NIM circuit breaker is OPEN — skipping request")
                    yield _format_sse("error", {
                        "ok": False,
                        "error": "llm_unavailable",
                        "message": (
                            "The AI assistant is temporarily unavailable. "
                            "Your cart is safe — please use the order panel to review and confirm."
                        ),
                    })
                    with contextlib.suppress(Exception):
                        await user_save_task
                    return

                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    _nim_breaker.record_failure(exc)
                    if first_byte_received:
                        logger.error("NIM stream broke mid-response: %r", exc)
                        yield _format_sse("error", {
                            "ok": False,
                            "error": "llm_error",
                            "message": f"AI stream interrupted: {exc}",
                            "timed_out": isinstance(exc, httpx.TimeoutException),
                        })
                        if text_in_this_round:
                            with contextlib.suppress(Exception):
                                await asyncio.to_thread(
                                    save_message,
                                    session_id=sid,
                                    restaurant_id=rid,
                                    role="assistant",
                                    content=text_in_this_round,
                                )
                        return

                    # Pre-first-byte failure — retry once after 1s (Phase 1)
                    if attempt == 0:
                        logger.warning("NIM pre-first-byte failure (attempt 1): %r", exc)
                        await asyncio.sleep(1.0)
                        continue

                    logger.error("NIM API failed after retry: %r", exc, exc_info=True)
                    yield _format_sse("error", {
                        "ok": False,
                        "error": "llm_error",
                        "message": f"AI service timed out or connection failed: {exc}",
                        "timed_out": isinstance(exc, httpx.TimeoutException),
                    })
                    return

                except httpx.HTTPStatusError as exc:
                    # 5xx server errors count against breaker; 4xx client errors do not
                    if exc.response.status_code >= 500:
                        _nim_breaker.record_failure(exc)
                    logger.error("NIM API HTTP status error: %r", exc, exc_info=True)
                    yield _format_sse("error", {
                        "ok": False,
                        "error": "llm_error",
                        "message": f"AI service returned HTTP error: {exc}",
                    })
                    return

                except asyncio.CancelledError:
                    # Client disconnected mid-stream; do not penalize circuit breaker
                    logger.info("Client disconnected from chat stream")
                    raise

                except Exception as exc:
                    _nim_breaker.record_failure(exc)
                    if first_byte_received:
                        logger.error("NIM stream error mid-response: %r", exc, exc_info=True)
                        yield _format_sse("error", {
                            "ok": False,
                            "error": "llm_error",
                            "message": f"AI stream error: {exc}",
                        })
                        return
                    logger.error("NIM API error: %r", exc, exc_info=True)
                    yield _format_sse("error", {
                        "ok": False,
                        "error": "llm_error",
                        "message": f"AI service error: {exc}",
                    })
                    return


        else:
            # ── Non-streaming fallback (NIM_STREAM=false) ─────────────────
            resp_data: dict[str, Any] | None = None
            for attempt in range(2):
                try:
                    resp = await http_client.post(
                        cfg.nvidia_endpoint, json=payload, headers=nim_headers
                    )
                    resp.raise_for_status()
                    resp_data = resp.json()
                    if ttft_ms is None:
                        ttft_ms = round((time.monotonic() - t_nim_start) * 1000, 1)
                        timing["ttft_ms"] = ttft_ms
                    break
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    logger.warning("NVIDIA API attempt %d failed (transient): %r", attempt + 1, exc)
                    if attempt == 1:
                        logger.error("NVIDIA API failed after retries: %r", exc, exc_info=True)
                        yield _format_sse("error", {
                            "ok": False,
                            "error": "llm_error",
                            "message": f"AI service timed out or connection failed: {exc}",
                            "timed_out": isinstance(exc, httpx.TimeoutException),
                        })
                        return
                    await asyncio.sleep(1.0)
                except Exception as exc:
                    logger.error("NVIDIA API error: %r", exc, exc_info=True)
                    yield _format_sse("error", {
                        "ok": False,
                        "error": "llm_error",
                        "message": f"AI service error: {exc}",
                    })
                    return

            if not resp_data:
                return

            choice = resp_data["choices"][0]
            msg_obj = choice.get("message", {})
            tool_calls_in_this_round = msg_obj.get("tool_calls") or []
            text_in_this_round = msg_obj.get("content") or ""
            if not permitted and not tool_calls_in_this_round and text_in_this_round:
                yield _format_sse("token", {"token": text_in_this_round})

        if not tool_calls_in_this_round:
            final_text_accumulated = text_in_this_round.strip()
            if permitted:
                final_text_accumulated = (
                    "Cart abhi jaisa tha waisa hi hai. Kaunsa item chahiye aur kitne?"
                    if hinglish else "Your cart is unchanged. Which menu item and quantity would you like?"
                )
                yield _format_sse("token", {"token": final_text_accumulated})
            elif UNVERIFIED_CART_CLAIM.search(final_text_accumulated):
                final_text_accumulated = (
                    "Cart abhi jaisa tha waisa hi hai." if hinglish else "Your cart is unchanged."
                )
            break

        for index, call in enumerate(tool_calls_in_this_round):
            call["id"] = call.get("id") or f"call_{iteration}_{index}"
            call["type"] = "function"
            function = call["function"]
            if not isinstance(function.get("arguments"), str):
                function["arguments"] = json.dumps(function.get("arguments", {}))
        messages.append({
            "role": "assistant",
            "content": text_in_this_round or None,
            "tool_calls": tool_calls_in_this_round,
        })

        async def run_tool(tc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bool, dict[str, Any] | None]:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            raw = fn.get("arguments", {})
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                args = None
            started = time.monotonic()
            if name in DRAFT_MUTATING_TOOLS and name not in permitted:
                result = {"ok": False, "error": "cart_edit_not_requested", "message": "Your cart is unchanged."}
                mutated, draft = True, None
            elif isinstance(args, dict):
                result, mutated, draft = await execute_tool_call(name, args, session_ctx, draft_id)
            else:
                result = {"ok": False, "error": "invalid_arguments", "message": "I couldn’t read that request."}
                mutated, draft = name in DRAFT_MUTATING_TOOLS, None
            tool_timings.append({"tool": name, "duration_ms": round((time.monotonic() - started) * 1000, 1)})
            return tc, result, mutated, draft

        if any(tc.get("function", {}).get("name") in DRAFT_MUTATING_TOOLS for tc in tool_calls_in_this_round):
            # A lookup in the same batch observes earlier edits, in the order requested.
            results = [await run_tool(tc) for tc in tool_calls_in_this_round]
        else:
            results = await asyncio.gather(*(run_tool(tc) for tc in tool_calls_in_this_round))

        entries = []
        latest_draft = None
        for tc, result, _mutated, draft in results:
            tc_id = tc["id"]
            name = tc.get("function", {}).get("name", "")
            result_json = json.dumps(result, ensure_ascii=False, default=str)
            entry = {"role": "tool", "content": result_json, "tool_call_id": tc_id}
            messages.append(entry)
            entries.append({**entry, "tool_name": name})
            if draft is not None:
                latest_draft = draft

        if entries:
            async def persist_tools(batch: list[dict[str, Any]]) -> None:
                await asyncio.shield(user_save_task)
                await asyncio.to_thread(save_messages, sid, rid, batch)

            tool_writes.append(_track_task(asyncio.create_task(persist_tools(entries))))

        if latest_draft is not None:
            timing.setdefault("first_draft_ms", round((time.monotonic() - t_start) * 1000, 1))
            yield _format_sse("draft", {"draft": latest_draft})

        if any(mutated for _, _, mutated, _ in results):
            messages_to_diner = [
                result["message"] for _, result, _, _ in results
                if not result.get("ok") and result.get("message")
            ]
            has_uncertain_result = any(
                result.get("error") in {"internal_error", "tool_timeout"} for _, result, _, _ in results
            )
            if latest_draft is not None and not has_uncertain_result:
                messages_to_diner.append(_describe_cart(latest_draft, hinglish=hinglish))
            final_text_accumulated = " ".join(dict.fromkeys(messages_to_diner))
            if final_text_accumulated:
                yield _format_sse("token", {"token": final_text_accumulated})
            break

    if not final_text_accumulated.strip():
        final_text_accumulated = (
            "Tumhari request verify nahi ho paayi. Cart check kar lo ya phir se poochho."
            if hinglish else "I couldn’t verify that request. Please check your cart or try asking again."
        )
        yield _format_sse("token", {"token": final_text_accumulated})

    # ── 9. Collect timing and emit done event ────────────────────────────────
    total_ms = round((time.monotonic() - t_start) * 1000, 1)
    timing["total_ms"] = total_ms
    timing["nim_rounds"] = nim_rounds
    timing["tools"] = tool_timings

    # Collect cache stats
    from maneki.cache import menu_cache, profile_cache, session_cache  # noqa: PLC0415
    timing["cache"] = {
        "menu": menu_cache.stats(),
        "session": session_cache.stats(),
        "profile": profile_cache.stats(),
    }

    timing_logger.info(
        json.dumps({
            "session_id": str(sid),
            "restaurant_id": str(rid),
            **timing,
        })
    )

    done_data: dict[str, Any] = {"message": final_text_accumulated}
    if cfg.debug_timing:
        done_data["timing"] = timing

    # Emit done FIRST — browser can render the complete message immediately.
    yield _format_sse("done", done_data)

    # ── 10. Persist messages (after done event) ──────────────────────────────
    # The done event was already emitted above, so the client receives the
    # response immediately with zero delay. Awaiting here ensures DB persistence
    # before closing the generator connection, while registering with
    # _pending_session_writes guarantees rapid follow-up requests won't miss it.
    with contextlib.suppress(Exception):
        await user_save_task
    if tool_writes:
        await asyncio.gather(*tool_writes, return_exceptions=True)

    assistant_save_task = _track_task(
        asyncio.create_task(
            asyncio.to_thread(
                save_message,
                session_id=sid,
                restaurant_id=rid,
                role="assistant",
                content=final_text_accumulated,
            )
        )
    )
    _pending_session_writes[sid] = assistant_save_task
    await assistant_save_task



def _describe_cart(draft: dict[str, Any], *, hinglish: bool = False) -> str:
    items = draft["items"]
    if not items:
        return "Tumhara cart khaali hai." if hinglish else "Your cart is empty."
    description = ", ".join(f"{item['qty']} × {item['name']}" for item in items[:3])
    if len(items) > 3:
        description += f" aur {len(items) - 3} items" if hinglish else f" and {len(items) - 3} more"
    if hinglish:
        return f"Cart mein {description} hai. Total ₹{draft['total']:.2f}. Ready ho toh Confirm Order tap karo."
    return f"Your cart has {description}. Total ₹{draft['total']:.2f}. Tap Confirm Order when you’re ready."


def _format_sse(event: str, data: dict[str, Any]) -> str:
    """Format an SSE frame with event and JSON data."""
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
