"""Conversation persistence service.

Handles:
  - Getting or creating a conversation for a session (one per session)
  - Saving user, assistant, and tool messages
  - Loading message history for chat restoration on refresh / device switch
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from maneki.db import get_db
from maneki.models import Conversation, Message

TABLE_CHAT_HOURS = 24
REPLY_FAILURE_EVENT = "waiter_reply_failed"

def get_or_create_conversation(
    session_id: UUID | str,
    restaurant_id: UUID | str,
) -> Conversation:
    """Return the conversation for this session, creating it if absent."""
    sid = str(session_id)
    rid = str(restaurant_id)
    db = get_db()

    res = (
        db.table("conversations")
        .select("*")
        .eq("session_id", sid)
        .limit(1)
        .execute()
    )
    rows = cast(list[dict[str, Any]], res.data) if res.data else []
    if rows:
        return _parse_conversation(rows[0])

    new_row: dict[str, Any] = {
        "id": str(uuid4()),
        "session_id": sid,
        "restaurant_id": rid,
    }
    insert_res = db.table("conversations").insert(new_row).execute()
    insert_rows = cast(list[dict[str, Any]], insert_res.data) if insert_res.data else []
    return _parse_conversation(insert_rows[0] if insert_rows else new_row)


def save_message(
    session_id: UUID | str,
    restaurant_id: UUID | str,
    role: str,
    content: str,
    tool_name: str | None = None,
    tool_call_id: str | None = None,
) -> Message:
    """Persist a single message to the conversation for this session.

    Creates the conversation row if it does not yet exist.
    Role must be one of: 'user', 'assistant', 'tool'.
    """
    return save_messages(session_id, restaurant_id, [{
        "role": role, "content": content, "tool_name": tool_name, "tool_call_id": tool_call_id,
    }])[0]


def save_messages(
    session_id: UUID | str,
    restaurant_id: UUID | str,
    entries: list[dict[str, Any]],
) -> list[Message]:
    """Persist a group of messages with one conversation lookup and one insert."""
    conv = get_or_create_conversation(session_id, restaurant_id)
    rows = [{
        "id": str(uuid4()),
        "conversation_id": str(conv.id),
        "role": entry["role"],
        "content": entry["content"][:8000],
        "tool_name": entry.get("tool_name"),
        "tool_call_id": entry.get("tool_call_id"),
    } for entry in entries]
    result = get_db().table("messages").insert(rows).execute()
    return [_parse_message(row) for row in cast(list[dict[str, Any]], result.data or rows)]


def load_messages(
    session_id: UUID | str,
    restaurant_id: UUID | str,
    limit: int = 50,
    *,
    roles: tuple[str, ...] = (),
    since: datetime | None = None,
) -> list[Message]:
    """Load the last `limit` messages for this session, oldest first.

    Returns an empty list for sessions with no conversation yet.
    """
    conv_res = (
        get_db().table("conversations")
        .select("id")
        .eq("session_id", str(session_id))
        .eq("restaurant_id", str(restaurant_id))
        .limit(1)
        .execute()
    )
    conv_rows = cast(list[dict[str, Any]], conv_res.data) if conv_res.data else []
    if not conv_rows:
        return []

    conv_id = conv_rows[0]["id"]
    db = get_db()
    query = db.table("messages").select("*").eq("conversation_id", str(conv_id))
    if roles:
        query = query.in_("role", list(roles))
    if since is not None:
        query = query.gte("created_at", since.isoformat())
    res = query.order("created_at", desc=True).order("id", desc=True).limit(limit).execute()
    rows = cast(list[dict[str, Any]], res.data) if res.data else []
    return [_parse_message(r) for r in reversed(rows)]


def load_table_messages(restaurant_id: UUID, table_number: int) -> list[dict[str, Any]]:
    """Read the latest guest-facing messages for a table from the current chat store."""
    tenant = str(restaurant_id)
    cutoff = (datetime.now(UTC) - timedelta(hours=TABLE_CHAT_HOURS)).isoformat()
    result = (
        get_db().table("messages").select(
            "id,role,content,created_at,conversations!inner(restaurant_id,sessions!inner(restaurant_id,table_number))"
        )
        .eq("conversations.restaurant_id", tenant).eq("conversations.sessions.restaurant_id", tenant)
        .eq("conversations.sessions.table_number", table_number)
        .in_("role", ["user", "assistant"]).gte("created_at", cutoff)
        .order("created_at", desc=True).order("id", desc=True).limit(50).execute()
    )
    rows = cast(list[dict[str, Any]], result.data)
    return [{
        "id": row["id"],
        "role": "bot" if row["role"] == "assistant" else "user",
        "message": row["content"],
        "created_at": row["created_at"],
    } for row in rows]


def _parse_conversation(raw: dict[str, Any]) -> Conversation:
    return Conversation(
        id=UUID(str(raw["id"])),
        session_id=UUID(str(raw["session_id"])),
        restaurant_id=UUID(str(raw["restaurant_id"])),
        created_at=datetime.fromisoformat(str(raw["created_at"])) if raw.get("created_at") else None,
    )


def _parse_message(raw: dict[str, Any]) -> Message:
    return Message(
        id=UUID(str(raw["id"])),
        conversation_id=UUID(str(raw["conversation_id"])),
        role=str(raw["role"]),
        content=str(raw["content"]),
        tool_name=str(raw["tool_name"]) if raw.get("tool_name") else None,
        tool_call_id=str(raw["tool_call_id"]) if raw.get("tool_call_id") else None,
        created_at=datetime.fromisoformat(str(raw["created_at"])) if raw.get("created_at") else None,
    )
