"""Restaurant-scoped staff sign-in and browser operations."""
from __future__ import annotations

import hashlib
import hmac
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field, StringConstraints, field_validator

from maneki.config import get_settings
from maneki.db import get_db
from maneki.errors import ForbiddenError, ManekiError, SessionExpiredError, UnauthorizedError
from maneki.rate_limit import limiter
from maneki.services.bots import table_bot
from maneki.services.conversations import TABLE_CHAT_HOURS, load_messages, load_table_messages
from maneki.services.menu import invalidate_menu_cache
from maneki.services.personas import TABLE_PERSONAS
from maneki.services.sessions import mark_table_verified
from maneki.services.staff_passwords import hash_staff_pin, verify_staff_pin
from maneki.services.table_overview import load_bill_previews, load_bot_tables, load_table_overview
from maneki.services.token import issue_table_pass

router = APIRouter(prefix="/staff", tags=["Staff"])
StaffRole = Literal["admin", "kds", "bot_manager"]
PaymentMethod = Literal["cash", "card", "upi"]


class Staff(BaseModel):
    id: UUID
    restaurant_id: UUID
    username: str
    role: StaffRole


class StaffLogin(BaseModel):
    restaurant_code: str = Field(min_length=1, max_length=32)
    username: str = Field(min_length=1, max_length=80)
    pin: str = Field(min_length=1, max_length=128)


def _staff_signature(credential_id: str, expires: str) -> str:
    cfg = get_settings()
    key = cfg.session_token_secret or cfg.admin_api_key
    return hmac.new(key.encode(), f"staff:{credential_id}:{expires}".encode(), hashlib.sha256).hexdigest()


def staff_identity(authorization: Annotated[str | None, Header()] = None) -> Staff:
    if not authorization or not authorization.startswith("Bearer "):
        raise UnauthorizedError("Sign in as restaurant staff.")
    try:
        credential_id, expires, signature = authorization[7:].split(".")
        UUID(credential_id)
        if int(expires) <= time.time() or not hmac.compare_digest(
            signature, _staff_signature(credential_id, expires),
        ):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise UnauthorizedError("Your staff session expired. Sign in again.") from exc
    result = (
        get_db().table("restaurant_credentials").select("id,restaurant_id,username,role")
        .eq("id", credential_id).limit(1).execute()
    )
    if not result.data:
        raise UnauthorizedError("Your staff account is unavailable.")
    return Staff.model_validate(result.data[0])


def require_staff_scope(staff: Staff | None, restaurant_id: UUID | str, *roles: StaffRole) -> None:
    # Internal admin integrations have their own server-held credential.
    if staff and (str(staff.restaurant_id) != str(restaurant_id) or staff.role not in roles):
        raise ForbiddenError("This staff account cannot perform that action.")


StaffIdentity = Annotated[Staff, Depends(staff_identity)]


def _login_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/login")
@limiter.limit("10/minute", key_func=_login_ip)
def login(request: Request, payload: StaffLogin) -> dict[str, Any]:
    db = get_db()
    restaurants = db.table("restaurants").select("id,name,code").eq(
        "code", payload.restaurant_code.strip().upper(),
    ).limit(1).execute().data
    if not restaurants:
        raise UnauthorizedError("Invalid restaurant code, username, or PIN.")
    restaurant = restaurants[0]
    credentials = (
        db.table("restaurant_credentials").select("id,restaurant_id,username,role,pin_hash")
        .eq("restaurant_id", str(restaurant["id"]))
        .eq("username", payload.username.strip().lower()).limit(1).execute().data
    )
    if not credentials:
        raise UnauthorizedError("Invalid restaurant code, username, or PIN.")
    row = cast(dict[str, Any], credentials[0])
    stored = row["pin_hash"]
    valid, upgrade = verify_staff_pin(payload.pin, stored)
    if not valid:
        raise UnauthorizedError("Invalid restaurant code, username, or PIN.")
    staff = Staff.model_validate(row)
    if upgrade:
        (db.table("restaurant_credentials").update({"pin_hash": hash_staff_pin(payload.pin)})
         .eq("id", str(staff.id)).eq("pin_hash", stored).execute())
    expires = int(time.time()) + 8 * 3600
    signature = _staff_signature(str(staff.id), str(expires))
    return {
        "credentialId": str(staff.id), "restaurantId": str(staff.restaurant_id),
        "restaurantName": restaurant["name"], "restaurantCode": restaurant["code"],
        "username": staff.username, "role": staff.role, "expiresAt": expires,
        "token": f"{staff.id}.{expires}.{signature}",
    }


@router.post("/table-passes/{table_number}")
def table_pass(table_number: Annotated[int, Field(ge=1)], staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin", "kds")
    _require_active_table(staff.restaurant_id, table_number)
    token, expires_at = issue_table_pass(staff.restaurant_id, table_number)
    return {"table_pass": token, "expires_at": expires_at}


def _require_active_table(restaurant_id: UUID, table_number: int) -> None:
    rows = (
        get_db().table("restaurant_tables").select("id").eq("restaurant_id", str(restaurant_id))
        .eq("table_number", table_number).eq("is_active", True).limit(1).execute().data
    )
    if not rows:
        raise ManekiError("Select an active table.", status=404, code="table_unavailable")


@router.post("/tables/{table_number}/visits/{session_id}/verify")
def verify_table_visit(
    table_number: Annotated[int, Field(ge=1)], session_id: UUID, staff: StaffIdentity,
) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    _require_active_table(staff.restaurant_id, table_number)
    if not mark_table_verified(session_id, staff.restaurant_id, table_number, require_request=True):
        raise ManekiError("This visit is unavailable. Refresh Live Tables.", status=404, code="visit_unavailable")
    return {"table_verified": True}


@router.get("/orders")
def orders(
    staff: StaffIdentity, start: datetime | None = None, end: datetime | None = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 250,
) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    query = get_db().table(get_settings().orders_table).select("*").eq("restaurant_id", str(staff.restaurant_id))
    if start:
        query = query.gte("created_at", start.isoformat())
    if end:
        query = query.lt("created_at", end.isoformat())
    return {"data": query.order("created_at", desc=True).limit(limit).execute().data}


@router.get("/tables")
def table_overview(staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    return load_table_overview(staff.restaurant_id)


@router.get("/bot-tables")
def bot_tables(staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "bot_manager")
    return load_bot_tables(staff.restaurant_id)


@router.get("/bot-visits/{session_id}/messages")
def bot_visit_messages(session_id: UUID, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "bot_manager")
    visits = cast(list[dict[str, Any]], get_db().table("sessions").select("table_number")
                  .eq("id", str(session_id)).eq("restaurant_id", str(staff.restaurant_id)).limit(1).execute().data)
    if not visits:
        raise ManekiError("Visit not found.", status=404, code="visit_not_found")
    messages = load_messages(session_id, staff.restaurant_id, roles=("user", "assistant"),
                             since=datetime.now(UTC) - timedelta(hours=TABLE_CHAT_HOURS))
    return {"table_number": visits[0]["table_number"], "data": [
        message.model_dump(include={"id", "role", "content", "created_at"}) for message in messages
    ]}


@router.get("/customers")
def customers(staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    result = (
        get_db().table(get_settings().customers_table).select("*").eq("restaurant_id", str(staff.restaurant_id))
        .order("visit_count", desc=True).limit(1000).execute()
    )
    return {"data": result.data}


@router.get("/feedback")
def feedback(staff: StaffIdentity, start: datetime | None = None, end: datetime | None = None) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    query = (
        get_db().table(get_settings().feedback_table).select("*,orders!inner(restaurant_id)")
        .eq("orders.restaurant_id", str(staff.restaurant_id))
    )
    if start:
        query = query.gte("created_at", start.isoformat())
    if end:
        query = query.lt("created_at", end.isoformat())
    return {"data": query.order("created_at", desc=True).limit(1000).execute().data}


@router.get("/bots")
def bots(staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin", "bot_manager")
    db = get_db()
    tenant = str(staff.restaurant_id)
    rows = db.table("bots").select("*").eq("restaurant_id", tenant).order("table_number").order("id").execute().data
    if staff.role == "admin":
        return {"data": rows}
    tables = (db.table("restaurant_tables").select("table_number,label,is_active").eq("restaurant_id", tenant)
              .order("table_number").execute().data)
    return {"data": rows, "tables": tables, "doraemon_for_all_tables": get_settings().doraemon_for_all_tables}


class BotCharacter(BaseModel):
    character_mode: str = Field(max_length=32)

    @field_validator("character_mode")
    @classmethod
    def valid_personality(cls, value: str) -> str:
        persona = TABLE_PERSONAS.get(value.strip().lower())
        if persona is None:
            raise ValueError("Select a supported personality.")
        return persona.name


class BotRegistration(BotCharacter):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    table_number: int = Field(ge=1)


@router.post("/bots", status_code=201)
def register_bot(payload: BotRegistration, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "bot_manager")
    db = get_db()
    tenant = str(staff.restaurant_id)
    tables = cast(list[dict[str, Any]], db.table("restaurant_tables").select("id").eq("restaurant_id", tenant)
                  .eq("table_number", payload.table_number).eq("is_active", True).limit(1).execute().data)
    if not tables:
        raise ManekiError("Select an active table in your restaurant.", status=404, code="table_unavailable")
    conflict = ManekiError("This table already has a bot.", status=409, code="table_bot_exists")
    if table_bot(staff.restaurant_id, payload.table_number):
        raise conflict

    # The table ID makes simultaneous registration attempts conflict on the existing primary key.
    try:
        rows = db.table("bots").insert({
            **payload.model_dump(), "id": tables[0]["id"], "restaurant_id": tenant,
            "status": None, "battery": None, "temperature": None,
        }).execute().data
    except APIError as exc:
        if exc.code == "23505":
            raise conflict from exc
        raise
    return {"data": rows[0]}


@router.patch("/bots")
def set_all_bot_characters(payload: BotCharacter, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "bot_manager")
    rows = (get_db().table("bots").update(payload.model_dump()).eq("restaurant_id", str(staff.restaurant_id))
            .execute().data)
    return {"data": rows, "updated": len(rows)}


class BotUpdate(BaseModel):
    character_mode: str | None = Field(None, max_length=32)
    status: Literal["offline", "online", "charging", "maintenance"] | None = None
    battery: int | None = Field(None, ge=0, le=100)

    @field_validator("character_mode")
    @classmethod
    def valid_personality(cls, value: str | None) -> str | None:
        return BotCharacter.valid_personality(value) if value is not None else None


@router.patch("/bots/{bot_id}")
def patch_bot(bot_id: UUID, payload: BotUpdate, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "bot_manager")
    values = payload.model_dump(exclude_none=True)
    if not values:
        raise ManekiError("Select a bot setting to update.", status=422, code="empty_update")
    result = (
        get_db().table("bots").update(values).eq("id", str(bot_id))
        .eq("restaurant_id", str(staff.restaurant_id)).execute()
    )
    if not result.data:
        raise ManekiError("Bot not found.", status=404, code="bot_not_found")
    return {"data": result.data[0]}


@router.get("/bots/{bot_id}/logs")
def bot_logs(bot_id: UUID, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "bot_manager")
    rows = cast(list[dict[str, Any]], get_db().table("bots").select("table_number").eq("id", str(bot_id))
                .eq("restaurant_id", str(staff.restaurant_id)).limit(1).execute().data)
    if not rows:
        raise ManekiError("Bot not found.", status=404, code="bot_not_found")
    number = rows[0]["table_number"]
    return {"data": load_table_messages(staff.restaurant_id, number) if number is not None else [],
            "source": "table", "table_number": number}


class MenuWrite(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    category: str = Field(min_length=1, max_length=100)
    price: float = Field(ge=0, allow_inf_nan=False)
    is_veg: bool = False
    is_spicy: bool = False
    allergens: list[str] = Field(default_factory=list, max_length=50)


@router.post("/menu")
def create_menu_item(payload: MenuWrite, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    values = {**payload.model_dump(), "restaurant_id": str(staff.restaurant_id), "is_available": True}
    result = get_db().table("menu_items").insert(values).execute()
    invalidate_menu_cache(staff.restaurant_id)
    return {"data": result.data[0]}


@router.put("/menu/{item_id}")
def edit_menu_item(item_id: UUID, payload: MenuWrite, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    result = (get_db().table("menu_items").update(payload.model_dump())
              .eq("id", str(item_id)).eq("restaurant_id", str(staff.restaurant_id)).execute())
    if not result.data:
        raise ManekiError("Menu item not found.", status=404, code="item_not_found")
    invalidate_menu_cache(staff.restaurant_id)
    return {"data": result.data[0]}


@router.delete("/menu/{item_id}")
def delete_menu_item(item_id: UUID, staff: StaffIdentity) -> dict[str, bool]:
    require_staff_scope(staff, staff.restaurant_id, "admin")
    get_db().table("menu_items").delete().eq("id", str(item_id)).eq("restaurant_id", str(staff.restaurant_id)).execute()
    invalidate_menu_cache(staff.restaurant_id)
    return {"ok": True}


class ServiceRequest(BaseModel):
    kind: Literal["staff", "bill"]
    payment_method: PaymentMethod | None = None


def request_table_service(session_id: UUID, payload: ServiceRequest) -> dict[str, Any]:
    try:
        result = get_db().rpc("request_table_service", {
            "p_session_id": str(session_id), "p_kind": payload.kind,
            "p_payment_method": payload.payment_method if payload.kind == "bill" else None,
        }).execute()
    except APIError as exc:
        if exc.message == "session_expired":
            raise SessionExpiredError() from exc
        if exc.message == "no_open_bill":
            raise ManekiError("There are no unpaid orders for this table.", code="no_open_bill", status=409) from exc
        raise
    return cast(dict[str, Any], result.data[0])


@router.get("/requests")
def service_queue(staff: StaffIdentity, include_bills: bool = False) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin", "kds")
    result = (get_db().table("staff_requests").select("*").eq("restaurant_id", str(staff.restaurant_id))
              .in_("status", ["pending", "acknowledged"]).order("created_at").execute())
    requests = cast(list[dict[str, Any]], result.data)
    if include_bills:
        session_ids = list(dict.fromkeys(row["session_id"] for row in requests if row["kind"] == "bill"))
        previews = load_bill_previews(staff.restaurant_id, session_ids)
        requests = [
            {**row, "bill": previews[row["session_id"]]} if row["kind"] == "bill" else row
            for row in requests
        ]
    return {"requests": requests}


class ServiceAction(BaseModel):
    action: Literal["acknowledge", "resolve", "settle", "close_empty"]
    payment_method: PaymentMethod | None = None
    order_ids: list[UUID] | None = Field(None, max_length=100)
    amount_due: Decimal | None = Field(None, ge=0, decimal_places=2, allow_inf_nan=False)


@router.patch("/requests/{request_id}")
def update_service_request(request_id: UUID, payload: ServiceAction, staff: StaffIdentity) -> dict[str, Any]:
    require_staff_scope(staff, staff.restaurant_id, "admin", "kds")
    db = get_db()
    if payload.action in ("settle", "close_empty"):
        empty = payload.action == "close_empty"
        if not empty and (payload.payment_method is None or not payload.order_ids or payload.amount_due is None):
            raise ManekiError("Review the bill and select the payment method received.",
                              status=422, code="bill_review_required")
        try:
            result = db.rpc("settle_reviewed_bill", {
                "p_restaurant_id": str(staff.restaurant_id), "p_request_id": str(request_id),
                "p_payment_method": None if empty else payload.payment_method,
                "p_order_ids": [] if empty else [str(order) for order in payload.order_ids or []],
                "p_amount_due": "0" if empty else str(payload.amount_due),
            }).execute()
        except APIError as exc:
            if exc.message == "delivery_pending":
                raise ManekiError("Mark all outstanding rounds delivered before settling the bill.",
                                  status=409, code="delivery_pending") from exc
            if exc.message == "bill_changed":
                raise ManekiError("The bill changed. Review the updated amount before recording payment.",
                                  status=409, code="bill_changed") from exc
            raise
    else:
        target = "acknowledged" if payload.action == "acknowledge" else "resolved"
        query = db.table("staff_requests").update({"status": target}).eq("id", str(request_id))
        query = query.eq("restaurant_id", str(staff.restaurant_id))
        if target == "resolved":
            query = query.eq("kind", "staff").in_("status", ["pending", "acknowledged"])
        else:
            query = query.in_("status", ["pending", "acknowledged"])
        result = query.execute()
    if not result.data:
        raise ManekiError("Request is unavailable. Refresh your queue.", status=404, code="request_not_found")
    return {"request": result.data[0]}
