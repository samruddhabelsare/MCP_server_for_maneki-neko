"""Tenant-filtered database reports with restaurant-local day boundaries."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from maneki.config import get_settings
from maneki.db import get_db
from maneki.errors import ValidationError


def _report_window(
    days: int, selection: str | None, start_date: str | None, end_date: str | None,
) -> tuple[int, str | None, str | None]:
    days = {"1d": 1, "7d": 7, "1m": 30}.get(selection or "", max(1, min(days, 365)))
    if selection == "all":
        return days, None, None
    if selection != "custom":
        return days, (datetime.now(UTC) - timedelta(days=days)).isoformat(), None

    zone = ZoneInfo(get_settings().report_timezone)
    try:
        first = date.fromisoformat(start_date) if start_date else None
        last = date.fromisoformat(end_date) if end_date else None
        if not first or not last or first > last:
            raise ValueError
        start = datetime.combine(first, time.min, zone)
        end = datetime.combine(last + timedelta(days=1), time.min, zone)
    except (ValueError, OverflowError) as exc:
        raise ValidationError("Choose a valid start and end date for the report.") from exc
    return (last - first).days + 1, start.isoformat(), end.isoformat()


def sales_summary(
    restaurant_id: str,
    days: int = 7,
    range: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    days, start, end = _report_window(days, range, start_date, end_date)
    result = get_db().rpc("report_sales", {
        "p_restaurant_id": str(restaurant_id), "p_start": start, "p_end": end,
        "p_timezone": get_settings().report_timezone,
    }).execute()
    return {"days": days, **cast(dict[str, Any], result.data)}


def feedback_summary(
    restaurant_id: str,
    days: int = 7,
    range: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    days, start, end = _report_window(days, range, start_date, end_date)
    result = get_db().rpc("report_feedback", {
        "p_restaurant_id": str(restaurant_id), "p_start": start, "p_end": end,
    }).execute()
    return {"days": days, **cast(dict[str, Any], result.data)}
