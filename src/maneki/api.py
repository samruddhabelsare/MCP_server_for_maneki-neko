"""FastAPI REST routes — non-LLM endpoints.

Handles:
  - Session lifecycle: POST /sessions, GET /sessions/{id}/history
  - Order panel interactions: GET /sessions/{id}/draft, PATCH/DELETE draft items
  - Order placement: POST /sessions/{id}/confirm
  - Order polling & payment: GET /orders/{id}/status, POST /orders/{id}/mark-billed
  - Feedback: POST /orders/{id}/feedback
  - Health check: GET /healthz

Auth model
----------
POST /sessions returns a short-lived HMAC-signed ``session_token`` (see
:mod:`maneki.services.token`).  All session-scoped endpoints require it as
``Authorization: Bearer <token>``.  The raw session UUID is **no longer**
accepted as a bearer token.

POST /orders/{id}/mark-billed additionally requires ``X-Admin-Key``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any
from uuid import UUID

import anyio
from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field

try:
    from supabase_auth.errors import AuthApiError
except ImportError:  # Older supported Supabase clients use this package name.
    from gotrue.errors import AuthApiError

from maneki.admin_api import AdminCredential
from maneki.config import get_settings
from maneki.db import get_db
from maneki.errors import ForbiddenError, ManekiError, SessionExpiredError, UnauthorizedError
from maneki.models import Session, ok
from maneki.orchestrator import stream_orchestrator_chat
from maneki.rate_limit import get_chat_rate_limit_key, limiter
from maneki.services.bots import active_waiter_character, character_for_table
from maneki.services.conversations import (
    REPLY_FAILURE_EVENT,
    ReplyOutcome,
    ReplyTurn,
    finish_reply_turn,
    load_messages,
    save_message,
)
from maneki.services.customers import invalidate_customer_profile, normalize_phone
from maneki.services.drafts import (
    clear_draft,
    format_draft,
    get_current_draft,
    remove_item,
    set_quantity,
)
from maneki.services.feedback import submit_feedback
from maneki.services.orders import (
    confirm_order,
    get_order,
    get_order_status,
    list_customer_history,
    list_session_orders,
    mark_billed,
    require_session_order,
)
from maneki.services.sessions import (
    create_session,
    get_session,
    invalidate_session_cache,
    mark_table_verified,
    request_visit_verification,
)
from maneki.services.token import issue_token, verify_table_pass, verify_token
from maneki.staff_api import (
    PaymentMethod,
    ServiceRequest,
    request_table_service,
    require_staff_scope,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_start_time = time.time()


# ── Request Models ────────────────────────────────────────────────────────────

class CreateSessionRequest(BaseModel):
    restaurant_id: UUID
    table_number: int = Field(ge=1)
    phone: str | None = Field(None, max_length=32)
    name: str | None = Field(None, max_length=100)
    preferences: list[str] | None = Field(None, max_length=20)
    character: str = Field("neko", max_length=32)
    guest: bool = False


class DraftVersion(BaseModel):
    draft_id: UUID
    revision: int = Field(ge=0)


class PatchDraftItemRequest(DraftVersion):
    qty: int = Field(ge=0)
    instructions: str | None = Field(None, max_length=200)


class MarkBilledRequest(BaseModel):
    payment_method: PaymentMethod = "cash"


class IdentifyRequest(BaseModel):
    access_token: str = Field(min_length=1, max_length=8192)
    name: str | None = Field(None, max_length=100)
    preferences: list[str] | None = Field(None, max_length=20)


class SubmitFeedbackRequest(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str | None = None


class ChatRequest(BaseModel):
    draft_id: UUID | None = None
    message: str = Field(..., min_length=1, max_length=2000)


class SeatVisit(BaseModel):
    table_pass: str = Field(min_length=1, max_length=256)


# ── Health ────────────────────────────────────────────────────────────────────

@router.get("/healthz", tags=["ops"])
def healthz() -> JSONResponse:
    """Liveness probe — returns 200 if the service is up.

    Also checks Supabase connectivity so Render health checks
    catch DB misconfiguration early.
    """
    db_ok = False
    db_error: str | None = None

    try:
        db = get_db()
        db.table("restaurants").select("id").limit(1).execute()
        db_ok = True
    except Exception:
        db_error = "Database unavailable"

    payload = {
        "status": "ok" if db_ok else "degraded",
        "uptime_seconds": round(time.time() - _start_time, 1),
        "supabase": "ok" if db_ok else f"error: {db_error}",
        "version": "0.1.0",
    }
    return JSONResponse(
        content=payload,
        status_code=200 if db_ok else 503,
    )


# ── Sessions ──────────────────────────────────────────────────────────────────

@router.post("/sessions", tags=["sessions"])
@limiter.limit("60/minute")
def create_session_endpoint(
    request: Request, payload: CreateSessionRequest, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Start a dining session, optionally with a verified Supabase phone identity."""
    table = (get_db().table("restaurant_tables").select("id")
             .eq("restaurant_id", str(payload.restaurant_id)).eq("table_number", payload.table_number)
             .eq("is_active", True).limit(1).execute())
    if not table.data:
        raise ManekiError("This table is unavailable. Choose an active table.", code="table_unavailable", status=404)
    phone = None
    if not payload.guest and payload.phone:
        if not authorization or not authorization.startswith("Bearer "):
            raise UnauthorizedError("Verify your phone number to sign in.")
        phone = _verified_phone(authorization[7:])
        if normalize_phone(payload.phone) != normalize_phone(phone):
            raise ForbiddenError("This phone number differs from the verified number.")

    session = create_session(
        restaurant_id=payload.restaurant_id,
        table_number=payload.table_number,
        character=character_for_table(payload.restaurant_id, payload.table_number, payload.character),
    )

    customer_data = (
        _identify_dining_session(session, phone, payload.name, payload.preferences) if phone else None
    )
    # Issue a short-lived HMAC-signed token so clients never send the raw UUID.
    token = issue_token(
        session.id,
        session_expires_at=session.expires_at,
        ttl_hours=get_settings().session_ttl_hours,
    )

    return ok(
        session_id=str(session.id),
        restaurant_id=str(session.restaurant_id),
        table_number=session.table_number,
        customer=customer_data,
        character=active_waiter_character(session.character),
        expires_at=session.expires_at.isoformat(),
        session_token=token,
    )


@router.post("/sessions/{id}/identify", tags=["sessions"])
def identify_customer(
    id: UUID, payload: IdentifyRequest, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    phone = _verified_phone(payload.access_token)
    return ok(customer=_identify_dining_session(session, phone, payload.name, payload.preferences))


def _identify_dining_session(
    session: Session, phone: str, name: str | None, preferences: list[str] | None,
) -> dict[str, Any]:
    try:
        result = get_db().rpc("identify_dining_session", {
            "p_session_id": str(session.id), "p_phone": normalize_phone(phone),
            "p_name": name.strip() or None if name else None, "p_preferences": preferences,
        }).execute()
    except APIError as exc:
        if exc.message == "session_expired":
            raise SessionExpiredError() from exc
        if exc.message == "customer_already_linked":
            raise ForbiddenError("A different customer is signed in for this visit.") from exc
        raise
    customer: dict[str, Any] = result.data[0]
    invalidate_session_cache(session.id)
    invalidate_customer_profile(customer["id"], session.restaurant_id)
    return customer


@router.get("/sessions/{id}/state", tags=["sessions"])
def dining_state(id: UUID, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    orders = list_session_orders(session.id)
    requests = (get_db().table("staff_requests").select("id,kind,status,payment_method,created_at")
                .eq("session_id", str(id)).order("created_at", desc=True).limit(20).execute().data)
    draft = get_current_draft(session.id, session.restaurant_id)
    return ok(
        draft=format_draft(draft), orders=[order.model_dump() for order in orders],
        outstanding_total=round(sum(order.total_amount for order in orders
                                    if order.status not in ("billed", "cancelled")), 2),
        requests=requests, character=active_waiter_character(session.character), table_verified=_is_seated(session),
        verification_requested=session.verification_requested_at is not None,
    )


@router.post("/sessions/{id}/requests", tags=["sessions"])
def create_service_request(
    id: UUID, payload: ServiceRequest, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    _require_seated(session)
    return ok(request=request_table_service(session.id, payload))


@router.post("/sessions/{id}/seat", tags=["sessions"])
@limiter.limit("12/minute", key_func=get_chat_rate_limit_key)
def seat_visit(
    request: Request, id: UUID, payload: SeatVisit, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    if session.seated_at is None:
        verify_table_pass(payload.table_pass, session.restaurant_id, session.table_number)
        rows = (get_db().table("restaurant_tables").select("id").eq("restaurant_id", str(session.restaurant_id))
                .eq("table_number", session.table_number).eq("is_active", True).limit(1).execute().data)
        if not rows:
            raise ForbiddenError("This table is no longer available.")
        if not mark_table_verified(id, session.restaurant_id, session.table_number):
            raise SessionExpiredError()
    return ok(table_verified=True)


@router.get("/sessions/{id}/table-verification", tags=["sessions"])
def table_verification(id: UUID, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    session = _verify_session_access(id, authorization, fresh=True)
    return ok(table_verified=_is_seated(session), verification_requested=session.verification_requested_at is not None)


@router.post("/sessions/{id}/table-verification", tags=["sessions"])
@limiter.limit("12/minute", key_func=get_chat_rate_limit_key)
def request_table_verification(request: Request, id: UUID, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    session = _verify_session_access(id, authorization, fresh=True)
    if not _is_seated(session) and session.verification_requested_at is None:
        rows = (get_db().table("restaurant_tables").select("id").eq("restaurant_id", str(session.restaurant_id))
                .eq("table_number", session.table_number).eq("is_active", True).limit(1).execute().data)
        if not rows:
            raise ForbiddenError("This table is no longer available.")
        session = request_visit_verification(session)
    return ok(table_verified=_is_seated(session), verification_requested=session.verification_requested_at is not None)


@router.get("/sessions/{id}/voice-access", tags=["sessions"])
def voice_access(id: UUID, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_seated(_verify_session_access(id, authorization))
    return ok()


@router.get("/sessions/{id}/draft", tags=["drafts"])
def get_session_draft_endpoint(id: UUID, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    return ok(draft=format_draft(get_current_draft(session.id, session.restaurant_id)))


@router.patch("/sessions/{id}/draft/items/{name:path}", tags=["drafts"])
def patch_draft_item_endpoint(
    id: UUID, name: str, payload: PatchDraftItemRequest, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    draft = set_quantity(session.id, session.restaurant_id, name, payload.qty, payload.instructions,
                         payload.draft_id, payload.revision)
    return ok(draft=format_draft(draft))


@router.delete("/sessions/{id}/draft/items/{name:path}", tags=["drafts"])
def delete_draft_item_endpoint(
    id: UUID, name: str, draft_id: UUID, revision: int, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    return ok(draft=format_draft(remove_item(session.id, session.restaurant_id, name, draft_id, revision)))


@router.post("/sessions/{id}/draft/clear", tags=["drafts"])
def clear_session_draft_endpoint(
    id: UUID, payload: DraftVersion, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    session = _verify_session_access(id, authorization)
    return ok(draft=format_draft(clear_draft(session.id, session.restaurant_id, payload.draft_id, payload.revision)))


@router.post("/sessions/{id}/confirm", tags=["orders"])
def confirm_session_order_endpoint(
    id: UUID, payload: DraftVersion, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_seated(_verify_session_access(id, authorization))
    order = confirm_order(id, payload.draft_id, payload.revision)
    return ok(order=order.model_dump())


@router.get("/sessions/{id}/history", tags=["customers"])
def get_session_history_endpoint(
    id: UUID,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Retrieve customer's past orders (last 10)."""
    session = _verify_session_access(id, authorization)
    if not session.customer_id:
        return ok(orders=[])

    orders = list_customer_history(
        customer_id=session.customer_id,
        restaurant_id=session.restaurant_id,
        limit=10,
    )
    return ok(orders=[o.model_dump() for o in orders])


@router.get("/sessions/{id}/messages", tags=["conversations"])
def get_session_messages_endpoint(
    id: UUID,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Load conversation messages for chat restoration on page refresh or device switch.

    Returns the last 50 messages in chronological order.
    """
    session = _verify_session_access(id, authorization)
    messages = load_messages(
        session_id=session.id,
        restaurant_id=session.restaurant_id,
        limit=50,
        roles=("user", "assistant"),
    )
    return ok(messages=[m.model_dump() for m in messages])


@router.post("/sessions/{id}/chat", tags=["chat"])
@limiter.limit("30/minute", key_func=get_chat_rate_limit_key)
async def session_chat_endpoint(
    request: Request,  # required by slowapi rate limiter
    id: UUID,
    payload: ChatRequest,
    authorization: str | None = Header(default=None),
) -> StreamingResponse:
    """Stream chat interaction with the AI waiter via Server-Sent Events (SSE).

    Rate-limited to 30 messages/minute per IP (protects NIM token cost).
    Runs the server-side tool-calling loop (NVIDIA NIM) bound to the session.
    Emits token events, draft events on cart changes, and done event upon completion.
    """
    session = await asyncio.to_thread(_verify_session_access, id, authorization)
    reply_turn = ReplyTurn()
    character = active_waiter_character(session.character)
    generator = stream_orchestrator_chat(
        session_id=session.id,
        restaurant_id=session.restaurant_id,
        table_number=session.table_number,
        customer_id=session.customer_id,
        character=character,
        user_message=payload.message,
        reply_turn=reply_turn,
        **({"draft_id": payload.draft_id} if payload.draft_id else {}),
    )
    return StreamingResponse(
        _observe_chat_reply(generator, session, reply_turn, character=character),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _observe_chat_reply(
    chat: AsyncGenerator[str, None], session: Session, turn: ReplyTurn,
    *, character: str | None = None,
) -> AsyncGenerator[str, None]:
    outcome: ReplyOutcome = "interrupted"
    try:
        async with aclosing(chat):
            if character is not None:
                yield f"event: waiter\ndata: {json.dumps({'character': character})}\n\n"
            async for event in chat:
                if event.startswith("event: error\n"):
                    data = json.loads(event.partition("\ndata: ")[2])
                    outcome = "timed_out" if data.get("timed_out") is True else "failed"
                elif event.startswith("event: done\n"):
                    outcome = "replied"
                yield event
    except Exception:
        if outcome == "interrupted":
            outcome = "failed"
        raise
    finally:
        with anyio.CancelScope(shield=True):
            try:
                if turn.write is not None:
                    conversation_id = await asyncio.shield(turn.write)
                    await asyncio.to_thread(finish_reply_turn, conversation_id, turn.id, outcome)
                elif outcome in ("failed", "timed_out"):
                    await asyncio.to_thread(
                        save_message, session.id, session.restaurant_id, "tool", outcome,
                        tool_name=REPLY_FAILURE_EVENT,
                    )
            except Exception:
                logger.warning("Could not record waiter reply status", exc_info=True)


# ── Orders ────────────────────────────────────────────────────────────────────

@router.get("/orders/{id}/status", tags=["orders"])
def get_order_status_endpoint(id: UUID, session_id: UUID, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _verify_session_access(session_id, authorization)
    require_session_order(session_id, id)
    status_data = get_order_status(id)
    return ok(**status_data)


@router.post("/orders/{id}/mark-billed", tags=["orders"])
def mark_billed_endpoint(id: UUID, payload: MarkBilledRequest, staff: AdminCredential) -> dict[str, Any]:
    """Record payment method and mark order as billed.

    Requires ``X-Admin-Key`` header.
    """
    if staff:
        require_staff_scope(staff, get_order(id).restaurant_id, "admin")
    order = mark_billed(order_id=id, payment_method=payload.payment_method)
    return ok(order=order.model_dump())


@router.post("/orders/{id}/feedback", tags=["orders"])
def submit_feedback_endpoint(
    id: UUID, payload: SubmitFeedbackRequest, session_id: UUID, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Submit rating and comments for a placed order."""

    _verify_session_access(session_id, authorization)
    require_session_order(session_id, id)
    fb = submit_feedback(order_id=id, rating=payload.rating, comment=payload.comment)
    return ok(feedback=fb.model_dump())


# ── Helpers ───────────────────────────────────────────────────────────────────


def _is_seated(session: Session) -> bool:
    return session.seated_at is not None or not get_settings().table_passes_required


def _require_seated(session: Session) -> None:
    if not _is_seated(session):
        raise ManekiError("Request table verification from staff to continue.", code="table_pass_required", status=403)


def _verify_session_access(session_id: UUID, authorization: str | None, *, fresh: bool = False) -> Session:
    """Require a valid HMAC-signed session token and return the active session.

    The ``Authorization: Bearer <token>`` header is **mandatory**.  The token
    must have been issued by :func:`~maneki.services.token.issue_token` for
    this exact session UUID.

    Raises:
        UnauthorizedError: Header is missing, token is invalid/expired, or the
            embedded session ID does not match the URL parameter.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise UnauthorizedError("Authorization header is required")

    raw_token = authorization[7:].strip()
    token_session_id = verify_token(raw_token)  # raises UnauthorizedError if bad

    if token_session_id != session_id:
        raise UnauthorizedError("Token session ID does not match the requested session")

    return get_session(session_id, fresh=fresh)


def _verified_phone(access_token: str) -> str:
    try:
        response = get_db().auth.get_user(access_token)
    except AuthApiError as exc:
        raise UnauthorizedError("Verify your phone number to sign in.") from exc
    user = response.user if response else None
    if not user or not user.phone or not user.phone_confirmed_at:
        raise UnauthorizedError("Verify your phone number to sign in.")
    return user.phone if user.phone.startswith("+") else "+" + user.phone
