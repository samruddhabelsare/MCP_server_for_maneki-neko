"""Order processing and lifecycle management service.

Handles:
  - Atomic confirmation of drafts into orders via Postgres RPC
  - Total recalculation against live DB menu prices at confirm time
  - Status lifecycle transitions and validation
  - Payment recording (mark_billed)
  - Historical order listing
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, cast
from uuid import UUID

from maneki.config import get_settings
from maneki.db import get_db
from maneki.errors import (
    DraftNotFoundError,
    EmptyDraftError,
    InvalidStatusTransitionError,
    ItemUnavailableError,
    ManekiError,
    OrderNotFoundError,
    SessionExpiredError,
)
from maneki.models import (
    ORDER_TRANSITIONS,
    Order,
    OrderItem,
)
from maneki.services.drafts import get_or_create_draft
from maneki.services.menu import load_menu
from maneki.services.sessions import get_session


def confirm_order(
    session_id: UUID | str, draft_id: UUID | str | None = None, revision: int | None = None,
) -> Order:
    """Confirm an exact draft revision, with validation inside the database transaction."""
    session = get_session(session_id)
    if draft_id is None:
        # Keep legacy single-round service callers working.
        confirmed = _session_drafts(session_id, status="confirmed").limit(1).execute().data
        if confirmed:
            return get_order(cast(list[dict[str, Any]], confirmed)[0]["order_id"])
        draft = get_or_create_draft(session.id, session.restaurant_id)
        draft_id, revision = draft.id, draft.revision
    if revision is None:
        raise ManekiError("A cart revision is required.", code="missing_revision", status=422)

    result = get_db().rpc("confirm_dining_draft", {
        "p_session_id": str(session.id),
        "p_draft_id": str(draft_id),
        "p_revision": revision,
    }).execute()
    data = cast(dict[str, Any], result.data)
    if "order" in data:
        return _parse_order(data["order"])
    match data.get("error"):
        case "session_expired":
            raise SessionExpiredError()
        case "draft_not_found":
            raise DraftNotFoundError()
        case "empty_draft":
            raise EmptyDraftError()
        case "order_not_found":
            raise OrderNotFoundError()
        case "item_unavailable":
            raise ItemUnavailableError(str(data["item"]))
        case "draft_changed":
            raise ManekiError("Your cart changed. Review it before confirming.", code="draft_changed", status=409)
        case _:
            raise ManekiError("Could not confirm the order.")


def _session_drafts(session_id: UUID | str, status: str) -> Any:
    return (
        get_db().table("order_drafts").select("order_id")
        .eq("session_id", str(session_id)).eq("status", status)
    )


def list_session_orders(session_id: UUID | str) -> list[Order]:
    drafts = _session_drafts(session_id, status="confirmed").execute().data
    order_ids = [row["order_id"] for row in cast(list[dict[str, Any]], drafts or []) if row.get("order_id")]
    if not order_ids:
        return []
    result = (
        get_db().table(get_settings().orders_table).select("*")
        .in_("id", order_ids).order("created_at").execute()
    )
    return [_parse_order(row) for row in cast(list[dict[str, Any]], result.data or [])]


def require_session_order(session_id: UUID | str, order_id: UUID | str) -> None:
    result = _session_drafts(session_id, status="confirmed").eq("order_id", str(order_id)).limit(1).execute()
    if not result.data:
        raise OrderNotFoundError()


def get_order(order_id: UUID | str) -> Order:
    """Retrieve an order by ID."""
    cfg = get_settings()
    db = get_db()
    res = db.table(cfg.orders_table).select("*").eq("id", str(order_id)).limit(1).execute()
    rows = cast(list[dict[str, Any]], res.data) if res.data else []
    if not rows:
        raise OrderNotFoundError(str(order_id))

    return _parse_order(rows[0])


def get_order_status(order_id: UUID | str) -> dict[str, Any]:
    """Retrieve current status and summary for polling."""
    order = get_order(order_id)
    return {
        "order_id": str(order.id),
        "status": order.status,
        "table_number": order.table_number,
        "items": [it.model_dump() for it in order.items],
        "total_amount": order.total_amount,
        "payment_method": order.payment_method,
        "created_at": order.created_at.isoformat() if order.created_at else None,
    }


def update_order_status(order_id: UUID | str, new_status: str) -> Order:
    """Update order status following the strict lifecycle transitions."""
    order = get_order(order_id)
    current = order.status.lower()
    target = new_status.lower()

    allowed = ORDER_TRANSITIONS.get(current, [])
    if target not in allowed:
        raise InvalidStatusTransitionError(current=current, attempted=target, allowed=allowed)

    cfg = get_settings()
    db = get_db()
    res = (
        db.table(cfg.orders_table)
        .update({"status": target})
        .eq("id", str(order.id))
        .eq("status", order.status)
        .execute()
    )
    rows = cast(list[dict[str, Any]], res.data) if res.data else []
    if not rows:
        raise ManekiError("The order status changed. Refresh and try again.", code="order_changed", status=409)
    return _parse_order(rows[0])


def mark_billed(order_id: UUID | str, payment_method: str = "cash") -> Order:
    """Transition an order to billed with recorded payment method."""
    order = get_order(order_id)
    current = order.status.lower()

    # Billed is allowed from delivered (or preparing/ready in manual overrides if allowed)
    allowed = ORDER_TRANSITIONS.get(current, [])
    if "billed" not in allowed and current != "billed":
        raise InvalidStatusTransitionError(current=current, attempted="billed", allowed=allowed)

    cfg = get_settings()
    db = get_db()
    res = (
        db.table(cfg.orders_table)
        .update({"status": "billed", "payment_method": payment_method})
        .eq("id", str(order.id))
        .eq("status", order.status)
        .execute()
    )
    rows = cast(list[dict[str, Any]], res.data) if res.data else []
    if not rows:
        raise ManekiError("The order status changed. Refresh and try again.", code="order_changed", status=409)
    return _parse_order(rows[0])


def list_customer_history(
    customer_id: UUID | str,
    restaurant_id: UUID | str,
    limit: int = 10,
) -> list[Order]:
    """Retrieve customer's past orders ordered by created_at descending."""
    cfg = get_settings()
    db = get_db()
    res = (
        db.table(cfg.orders_table)
        .select("*")
        .eq("customer_id", str(customer_id))
        .eq("restaurant_id", str(restaurant_id))
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    rows = cast(list[dict[str, Any]], res.data) if res.data else []
    return [_parse_order(r) for r in rows]


def get_customer_order_history(
    customer_id: UUID | str | None,
    restaurant_id: UUID | str,
    limit: int = 5,
) -> dict[str, Any]:
    """Return formatted past orders for a customer session (or empty for guests)."""
    if not customer_id:
        return {
            "orders": [],
            "count": 0,
            "message": "No customer history available for guest sessions.",
        }
    clamped_limit = min(max(int(limit), 1), 10)
    orders = list_customer_history(
        customer_id=customer_id,
        restaurant_id=restaurant_id,
        limit=clamped_limit,
    )
    formatted_orders = [
        {
            "order_id": str(o.id),
            "status": o.status,
            "table_number": o.table_number,
            "items": [it.model_dump() for it in o.items],
            "total_amount": o.total_amount,
            "created_at": o.created_at.isoformat() if o.created_at else None,
        }
        for o in orders
    ]
    if not formatted_orders:
        return {
            "orders": [],
            "count": 0,
            "message": "No previous orders found for this customer.",
        }
    return {"orders": formatted_orders, "count": len(formatted_orders)}


def get_latest_active_order(
    session_id: UUID | str,
) -> Order | None:
    """Retrieve latest non-billed order for this session's customer/table."""
    orders = list_session_orders(session_id)
    return next((order for order in reversed(orders) if order.status not in ("billed", "cancelled")), None)


def list_active_orders(restaurant_id: UUID | str) -> list[dict[str, Any]]:
    """Retrieve all active orders (pending, preparing, ready) for a restaurant.

    Resolves `is_veg` flag for each item from the restaurant menu.
    Orders are returned in chronological order (earliest first for KDS).
    """
    cfg = get_settings()
    db = get_db()

    # Build menu is_veg lookup map
    menu_items = load_menu(restaurant_id, include_unavailable=True)
    veg_map = {m.name.lower().strip(): m.is_veg for m in menu_items}

    active_statuses = ["pending", "preparing", "ready"]
    res = (
        db.table(cfg.orders_table)
        .select("*")
        .eq("restaurant_id", str(restaurant_id))
        .in_("status", active_statuses)
        .order("created_at", desc=False)
        .execute()
    )
    all_orders = cast(list[dict[str, Any]], res.data) if res.data else []

    active_set = set(active_statuses)
    active = [o for o in all_orders if str(o.get("status", "")).lower() in active_set]

    formatted: list[dict[str, Any]] = []
    for o in active:
        raw_items = o.get("items") or []
        items_list: list[dict[str, Any]] = []
        if isinstance(raw_items, list):
            for it in raw_items:
                if isinstance(it, dict):
                    name = str(it.get("name", ""))
                    is_veg = it.get("is_veg")
                    if is_veg is None:
                        is_veg = veg_map.get(name.lower().strip(), False)
                    items_list.append(
                        {
                            "name": name,
                            "qty": int(it.get("qty", 1)),
                            "is_veg": bool(is_veg),
                            "instructions": str(it.get("instructions") or ""),
                        }
                    )
        formatted.append(
            {
                "id": str(o.get("id")),
                "table_number": int(o.get("table_number", 1)),
                "status": str(o.get("status", "pending")),
                "items": items_list,
                "created_at": str(o.get("created_at") or ""),
            }
        )

    return formatted


def _parse_order(raw: dict[str, Any]) -> Order:
    raw_items = raw.get("items") or []
    items: list[OrderItem] = []
    if isinstance(raw_items, list):
        for it in raw_items:
            if isinstance(it, dict):
                items.append(
                    OrderItem(
                        name=str(it["name"]),
                        qty=int(it["qty"]),
                        price=float(it["price"]),
                        instructions=str(it.get("instructions") or ""),
                    )
                )

    return Order(
        id=UUID(str(raw["id"])),
        restaurant_id=UUID(str(raw["restaurant_id"])),
        customer_id=UUID(str(raw["customer_id"])) if raw.get("customer_id") else None,
        table_number=int(raw["table_number"]),
        items=items,
        total_amount=float(raw.get("total_amount") or 0.0),
        status=str(raw.get("status") or "pending"),
        payment_method=str(raw.get("payment_method") or "cash"),
        customer_phone=str(raw["customer_phone"]) if raw.get("customer_phone") else None,
        bot_id=UUID(str(raw["bot_id"])) if raw.get("bot_id") else None,
        created_at=datetime.fromisoformat(str(raw["created_at"])) if raw.get("created_at") else None,
    )
