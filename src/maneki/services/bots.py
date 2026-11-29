"""Table bot assignments used by both staff and customer sessions."""
from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from maneki.config import get_settings
from maneki.db import get_db
from maneki.services.personas import TABLE_PERSONAS


def table_bot(restaurant_id: UUID, table_number: int) -> dict[str, Any] | None:
    """Resolve existing assignments consistently, including legacy duplicate rows."""
    result = (
        get_db().table("bots").select("id,character_mode")
        .eq("restaurant_id", str(restaurant_id)).eq("table_number", table_number)
        .order("created_at").order("id").limit(1).execute()
    )
    rows = cast(list[dict[str, Any]], result.data)
    return rows[0] if rows else None


def character_for_table(restaurant_id: UUID, table_number: int, requested: str) -> str:
    bot = table_bot(restaurant_id, table_number)
    persona = TABLE_PERSONAS.get((bot["character_mode"] or "").strip().lower()) if bot else None
    return persona.name if persona else requested


def active_waiter_character(saved_character: str) -> str:
    """Apply the showcase override without altering the saved table or visit."""
    return TABLE_PERSONAS["doraemon"].name if get_settings().doraemon_for_all_tables else saved_character
