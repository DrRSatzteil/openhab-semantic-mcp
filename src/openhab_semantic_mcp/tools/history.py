"""
History tool for OpenHAB semantic MCP server.

Reads persisted item states (past values and forecast time series with future
timestamps) and condenses them into an LLM-friendly summary.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import Field

from ..monitoring.models import get_timezone_aware_datetime
from ..search.error_handler import handle_error

logger = logging.getLogger(__name__)

MAX_RAW_POINTS = 48
MAX_TRANSITIONS = 100
MAX_SPAN = timedelta(days=31)

_RELATIVE = re.compile(r"^([+-])\s*(\d+)\s*([mhdw])$", re.IGNORECASE)
_UNIT_FACTOR = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
_NUMBER = re.compile(r"^\s*(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)")

Resolution = Literal["auto", "raw", "hour", "day"]


def parse_time(value: Optional[str], now: datetime) -> datetime:
    """Parse a time expression relative to `now` (timezone-aware, local tz).

    Accepted: "now", "today", "yesterday", "tomorrow" (start of that local day),
    relative offsets like "-24h", "+2d", "-30m", "+1w", or an ISO 8601 datetime
    (without offset it is interpreted in the local timezone).
    """
    text = (value or "now").strip().lower()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if text == "now":
        return now
    if text == "today":
        return midnight
    if text == "yesterday":
        return midnight - timedelta(days=1)
    if text == "tomorrow":
        return midnight + timedelta(days=1)
    match = _RELATIVE.match(text)
    if match:
        sign, amount, unit = match.groups()
        delta = timedelta(**{_UNIT_FACTOR[unit.lower()]: int(amount)})
        return now + delta if sign == "+" else now - delta
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as e:
        raise ValueError(
            f"Invalid time '{value}'. Use 'now', 'today', 'yesterday', 'tomorrow', "
            "a relative offset like '-24h' / '+2d', or an ISO datetime."
        ) from e
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=now.tzinfo)
    return parsed


def to_openhab_utc(dt: datetime) -> str:
    """Format a datetime for the openHAB persistence REST API (UTC)."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{dt.astimezone(timezone.utc).microsecond // 1000:03d}Z"
    )


def parse_number(state: Any) -> Optional[float]:
    """Return the numeric value of a persisted state ("21.5", "678 W"), else None."""
    if state is None:
        return None
    match = _NUMBER.match(str(state))
    return float(match.group(1)) if match else None


def _fmt_time(dt: datetime) -> str:
    return dt.isoformat(timespec="minutes")


def _round(value: float) -> float:
    return round(value, 2)


def _choose_resolution(resolution: str, count: int, span: timedelta) -> str:
    if resolution != "auto":
        return resolution
    if count <= MAX_RAW_POINTS:
        return "raw"
    return "hour" if span <= timedelta(days=3) else "day"


def _bucket_start(dt: datetime, resolution: str) -> datetime:
    if resolution == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def summarize(
    points: List[Tuple[datetime, str]], resolution: Resolution, span: timedelta
) -> Dict[str, Any]:
    """Condense (time, state) points into a summary plus series."""
    if not points:
        return {"count": 0, "series": []}

    numeric = [(t, parse_number(s)) for t, s in points]
    if all(v is not None for _, v in numeric):
        values = [v for _, v in numeric]
        t_min, v_min = min(numeric, key=lambda p: p[1])
        t_max, v_max = max(numeric, key=lambda p: p[1])
        result: Dict[str, Any] = {
            "count": len(points),
            "numeric": True,
            "first": {"time": _fmt_time(numeric[0][0]), "value": _round(numeric[0][1])},
            "last": {"time": _fmt_time(numeric[-1][0]), "value": _round(numeric[-1][1])},
            "min": {"time": _fmt_time(t_min), "value": _round(v_min)},
            "max": {"time": _fmt_time(t_max), "value": _round(v_max)},
            "avg": _round(sum(values) / len(values)),
        }
        used = _choose_resolution(resolution, len(points), span)
        result["resolution"] = used
        if used == "raw":
            series = [{"time": _fmt_time(t), "value": _round(v)} for t, v in numeric]
            if len(series) > MAX_RAW_POINTS * 4:
                result["truncated"] = True
                series = series[-MAX_RAW_POINTS * 4 :]
            result["series"] = series
        else:
            buckets: Dict[datetime, List[float]] = {}
            for t, v in numeric:
                buckets.setdefault(_bucket_start(t, used), []).append(v)
            result["series"] = [
                {
                    "start": _fmt_time(start),
                    "avg": _round(sum(vals) / len(vals)),
                    "min": _round(min(vals)),
                    "max": _round(max(vals)),
                }
                for start, vals in sorted(buckets.items())
            ]
        return result

    # Non-numeric states (Switch, Contact, String ...): report transitions only
    transitions = []
    previous = object()
    for t, s in points:
        if s != previous:
            transitions.append({"time": _fmt_time(t), "state": s})
            previous = s
    result = {"count": len(points), "numeric": False, "resolution": "changes"}
    if len(transitions) > MAX_TRANSITIONS:
        result["truncated"] = True
        transitions = transitions[-MAX_TRANSITIONS:]
    result["series"] = transitions
    return result


def register(mcp, *, openhab, inventory) -> None:
    @mcp.tool()
    def get_item_history(
        item_name: str = Field(..., description="Exact item name, as returned by get_items"),
        start: str = Field(
            "-24h",
            description="Start of the time range: 'now', 'today', 'yesterday', 'tomorrow', "
            "a relative offset like '-24h', '-7d', '+2h', or an ISO datetime (local time if no offset).",
        ),
        end: str = Field(
            "now",
            description="End of the time range, same formats as start. Use a future value "
            "(e.g. '+1d', 'tomorrow') to read forecasts.",
        ),
        resolution: Resolution = Field(
            "auto",
            description="'auto' (raw values for short series, otherwise hourly or daily buckets), "
            "'raw', 'hour' or 'day'.",
        ),
    ) -> Dict[str, Any]:
        """Read the history or forecast of a single item from openHAB persistence.

        Use this for questions about the past ("How warm was it last night?",
        "When was the door opened?") and about forecasts. Items whose point type
        is Forecast (e.g. PV production, consumption or battery forecasts) store
        their predicted values with FUTURE timestamps: their current state is
        only the prediction for now, so query a range like start='now', end='+1d'.

        Numeric items return first/last/min/max/avg plus a series (raw points or
        hourly/daily buckets with avg/min/max). Other items return their state
        transitions. Times are local time. Maximum range: 31 days.
        """
        try:
            item = inventory.get_item(item_name)
            if item is None:
                return {
                    "success": False,
                    "error_type": "ItemNotFoundError",
                    "message": f"Item '{item_name}' is not available. Use get_items to find item names.",
                }

            now = get_timezone_aware_datetime()
            start_dt = parse_time(start, now)
            end_dt = parse_time(end, now)
            if end_dt <= start_dt:
                raise ValueError("end must be after start")
            span = end_dt - start_dt
            if span > MAX_SPAN:
                raise ValueError("time range must not exceed 31 days")

            raw = openhab.get_persistence(
                item_name, to_openhab_utc(start_dt), to_openhab_utc(end_dt)
            )
            tz = now.tzinfo
            points = [
                (datetime.fromtimestamp(int(p["time"]) / 1000, tz), str(p.get("state")))
                for p in (raw.get("data") or [])
                if "time" in p
            ]
            points.sort(key=lambda p: p[0])

            result = summarize(points, resolution, span)
            unit = raw.get("unit") or (
                item.state.unit if item.state is not None else None
            )
            return {
                "success": True,
                "item": item_name,
                "label": item.label,
                "point": item.point,
                "property": item.property,
                "unit": unit,
                "start": _fmt_time(start_dt),
                "end": _fmt_time(end_dt),
                **result,
            }
        except Exception as e:  # noqa: BLE001 - converted to a tool error response
            return handle_error(logger, "get_item_history", e)
