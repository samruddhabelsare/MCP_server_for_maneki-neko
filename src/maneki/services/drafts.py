"""Draft order management service.

Handles adding, modifying quantities, removing, clearing, and fetching draft orders.
Ensures single open draft per session, validates menu availability and canonical prices,
and caps instructions to 200 characters.

Draft operations share the PostgreSQL session lock with checkout.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, cast
from uuid import UUID

from postgrest.exceptions import APIError

from maneki.db import get_db
from maneki.errors import (
    DraftNotFoundError,
    ItemUnavailableError,
    ManekiError,
    SessionExpiredError,
    ValidationError,
)
from maneki.models import Draft, DraftItem
from maneki.services.menu import get_menu_item


def get_or_create_draft(session_id: UUID | str, restaurant_id: UUID | str) -> Draft:
    """Return the open draft, creating it under the same lock as draft writes."""
    return _rpc_apply(session_id, "get")


def get_current_draft(session_id: UUID | str, restaurant_id: UUID | str) -> Draft:
    """Retrieve current open draft, creating one if not present."""
    return get_or_create_draft(session_id, restaurant_id)


def find_open_draft(session_id: UUID, restaurant_id: UUID, draft_id: UUID) -> Draft | None:
    """Read the specific open draft displayed by the client."""
    result = (
        get_db().table("order_drafts").select("*")
        .eq("id", str(draft_id)).eq("session_id", str(session_id))
        .eq("restaurant_id", str(restaurant_id)).eq("status", "open").limit(1).execute()
    )
    rows = cast(list[dict[str, Any]], result.data)
    return _parse_draft(rows[0]) if rows else None


def add_item(
    session_id: UUID | str,
    restaurant_id: UUID | str,
    name: str,
    qty: int = 1,
    instructions: str = "",
    draft_id: UUID | None = None,
) -> Draft:
    """Add quantity of an item to the draft (via draft_apply RPC).

    Resolves item name canonicalized against the menu (LIVE lookup).
    Rejects unavailable items.
    Accumulates quantity if the item already exists in the draft.
    """
    if qty < 1:
        raise ValidationError("Quantity must be at least 1.")

    menu_item = get_menu_item(restaurant_id, name)
    if not menu_item.is_available:
        raise ItemUnavailableError(menu_item.name)

    clean_instructions = instructions[:200].strip()
    return _rpc_apply(
        session_id=session_id,
        op="add",
        name=menu_item.name,
        qty=qty,
        price=menu_item.price,
        instructions=clean_instructions or None,
        draft_id=draft_id,
    )


def remove_item(
    session_id: UUID | str,
    restaurant_id: UUID | str,
    name: str,
    draft_id: UUID | None = None,
    revision: int | None = None,
) -> Draft:
    """Remove an item completely from the draft (via draft_apply RPC)."""
    # Attempt canonical name resolution; fall back to raw name if not found
    canonical_name = name
    try:
        menu_item = get_menu_item(restaurant_id, name)
        canonical_name = menu_item.name
    except Exception:
        pass

    return _rpc_apply(
        session_id=session_id,
        op="remove",
        name=canonical_name,
        draft_id=draft_id,
        revision=revision,
    )


def set_quantity(
    session_id: UUID | str,
    restaurant_id: UUID | str,
    name: str,
    qty: int,
    instructions: str | None = None,
    draft_id: UUID | None = None,
    revision: int | None = None,
) -> Draft:
    """Set absolute quantity of an item in the draft (via draft_apply RPC).

    qty = 0 removes the item. Live menu lookup validates availability.
    """
    if qty < 0:
        raise ValidationError("Quantity cannot be negative.")

    if qty == 0:
        return remove_item(session_id, restaurant_id, name, draft_id, revision)

    menu_item = get_menu_item(restaurant_id, name)
    if not menu_item.is_available:
        raise ItemUnavailableError(menu_item.name)

    return _rpc_apply(
        session_id=session_id,
        op="set",
        name=menu_item.name,
        qty=qty,
        price=menu_item.price,
        instructions=instructions[:200].strip() if instructions is not None else None,
        draft_id=draft_id,
        revision=revision,
    )


def clear_draft(
    session_id: UUID | str, restaurant_id: UUID | str,
    draft_id: UUID | None = None, revision: int | None = None,
) -> Draft:
    """Empty all items from the draft (via draft_apply RPC)."""
    return _rpc_apply(
        session_id=session_id,
        op="clear",
        draft_id=draft_id,
        revision=revision,
    )


def format_draft(draft: Draft) -> dict[str, Any]:
    """Format draft into the standard response shape for MCP tools and REST."""
    lines: list[dict[str, Any]] = []
    for item in draft.items:
        lines.append(
            {
                "name": item.name,
                "qty": item.qty,
                "price": item.price,
                "subtotal": round(item.price * item.qty, 2),
                "instructions": item.instructions,
            }
        )

    return {
        "draft_id": str(draft.id),
        "revision": draft.revision,
        "items": lines,
        "total": round(sum(line["subtotal"] for line in lines), 2),
        "item_count": sum(line["qty"] for line in lines),
    }


def _rpc_apply(
    session_id: UUID | str,
    op: str,
    name: str = "",
    qty: int = 1,
    price: float = 0.0,
    instructions: str | None = None,
    draft_id: UUID | None = None,
    revision: int | None = None,
) -> Draft:
    """Run a draft operation once, even when the outcome of a write is unknown."""
    try:
        result = get_db().rpc("dining_draft", {
            "p_session_id": str(session_id),
            "p_op": op,
            "p_name": name,
            "p_qty": qty,
            "p_price": price,
            "p_instructions": instructions,
            "p_draft_id": str(draft_id) if draft_id else None,
            "p_revision": revision,
        }).execute()
    except APIError as exc:
        if exc.message == "draft_changed":
            raise ManekiError("Your cart changed. Review it and try again.", code="draft_changed", status=409) from exc
        if exc.message == "session_expired":
            raise SessionExpiredError() from exc
        raise
    if not result.data:
        raise DraftNotFoundError()
    return _parse_draft(cast(list[dict[str, Any]], result.data)[0])


def _parse_draft(raw: dict[str, Any]) -> Draft:
    raw_items = raw.get("items") or []
    items: list[DraftItem] = []
    if isinstance(raw_items, list):
        for it in raw_items:
            if isinstance(it, dict):
                items.append(
                    DraftItem(
                        name=str(it["name"]),
                        qty=int(it["qty"]),
                        price=float(it["price"]),
                        instructions=str(it.get("instructions") or "")[:200],
                    )
                )

    return Draft(
        id=UUID(str(raw["id"])),
        session_id=UUID(str(raw["session_id"])),
        restaurant_id=UUID(str(raw["restaurant_id"])),
        items=items,
        status=str(raw.get("status") or "open"),
        revision=int(raw.get("revision", 0)),
        order_id=UUID(str(raw["order_id"])) if raw.get("order_id") else None,
        created_at=datetime.fromisoformat(str(raw["created_at"])) if raw.get("created_at") else None,
        updated_at=datetime.fromisoformat(str(raw["updated_at"])) if raw.get("updated_at") else None,
    )
