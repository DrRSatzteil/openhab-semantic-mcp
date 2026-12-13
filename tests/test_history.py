"""Tests for the item history tool."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from openhab_semantic_mcp.dto import Item, State
from openhab_semantic_mcp.monitoring.models import set_default_timezone
from openhab_semantic_mcp.tools import history
from openhab_semantic_mcp.tools.history import (
    parse_number,
    parse_time,
    summarize,
    to_openhab_utc,
)

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 13, 20, 30, tzinfo=BERLIN)


class TestParseTime:
    def test_keywords(self):
        assert parse_time("now", NOW) == NOW
        assert parse_time(None, NOW) == NOW
        assert parse_time("today", NOW) == datetime(2026, 12, 13, tzinfo=BERLIN)
        assert parse_time("tomorrow", NOW) == datetime(2026, 12, 14, tzinfo=BERLIN)
        assert parse_time("Yesterday", NOW) == datetime(2026, 12, 12, tzinfo=BERLIN)

    def test_relative(self):
        assert parse_time("-24h", NOW) == NOW - timedelta(hours=24)
        assert parse_time("+2d", NOW) == NOW + timedelta(days=2)
        assert parse_time("-30m", NOW) == NOW - timedelta(minutes=30)
        assert parse_time("+1w", NOW) == NOW + timedelta(weeks=1)

    def test_iso_without_offset_is_local(self):
        assert parse_time("2026-12-14T08:00", NOW) == datetime(2026, 12, 14, 8, tzinfo=BERLIN)

    def test_iso_with_offset(self):
        parsed = parse_time("2026-12-14T08:00:00+00:00", NOW)
        assert parsed == datetime(2026, 12, 14, 8, tzinfo=timezone.utc)

    def test_invalid(self):
        with pytest.raises(ValueError):
            parse_time("next week-ish", NOW)


def test_to_openhab_utc():
    assert to_openhab_utc(datetime(2026, 12, 14, 8, 0, 0, 123000, tzinfo=BERLIN)) == "2026-12-14T07:00:00.123Z"


def test_parse_number():
    assert parse_number("21.5") == 21.5
    assert parse_number("678 W") == 678.0
    assert parse_number("-3.2 °C") == -3.2
    assert parse_number("ON") is None
    assert parse_number(None) is None


def _series(start, values, step=timedelta(minutes=10)):
    return [(start + i * step, str(v)) for i, v in enumerate(values)]


class TestSummarize:
    def test_empty(self):
        assert summarize([], "auto", timedelta(hours=1)) == {"count": 0, "series": []}

    def test_numeric_raw(self):
        pts = _series(NOW, [20, 22, 19, 21])
        r = summarize(pts, "auto", timedelta(hours=1))
        assert r["resolution"] == "raw"
        assert r["min"]["value"] == 19 and r["max"]["value"] == 22
        assert r["avg"] == 20.5
        assert r["first"]["value"] == 20 and r["last"]["value"] == 21
        assert len(r["series"]) == 4

    def test_numeric_auto_hourly_buckets(self):
        start = datetime(2026, 12, 14, 0, 0, tzinfo=BERLIN)
        pts = _series(start, list(range(60)))  # 60 points over 10 hours
        r = summarize(pts, "auto", timedelta(hours=10))
        assert r["resolution"] == "hour"
        assert len(r["series"]) == 10
        assert r["series"][0] == {"start": "2026-12-14T00:00+01:00", "avg": 2.5, "min": 0, "max": 5}

    def test_numeric_auto_daily_for_long_span(self):
        start = datetime(2026, 12, 1, tzinfo=BERLIN)
        pts = _series(start, [1] * 100, step=timedelta(hours=2))
        r = summarize(pts, "auto", timedelta(days=9))
        assert r["resolution"] == "day"

    def test_non_numeric_transitions(self):
        pts = _series(NOW, ["OFF", "OFF", "ON", "ON", "OFF"])
        r = summarize(pts, "auto", timedelta(hours=1))
        assert r["numeric"] is False
        assert [p["state"] for p in r["series"]] == ["OFF", "ON", "OFF"]


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


class FakeOpenHAB:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def get_persistence(self, item_name, start_utc, end_utc):
        self.calls.append((item_name, start_utc, end_utc))
        return self.data


class FakeInventory:
    def __init__(self, items):
        self.items = items

    def get_item(self, name):
        return self.items.get(name)


def _tool(openhab, inventory):
    mcp = FakeMCP()
    history.register(mcp, openhab=openhab, inventory=inventory)
    return mcp.tools["get_item_history"]


def test_tool_forecast_future_range(monkeypatch):
    set_default_timezone("Europe/Berlin")
    monkeypatch.setattr(history, "get_timezone_aware_datetime", lambda: NOW)
    base = int(datetime(2026, 12, 14, 8, tzinfo=BERLIN).timestamp() * 1000)
    data = {"name": "pv_forecast", "unit": "W",
            "data": [{"time": base, "state": "42"}, {"time": base + 3_600_000, "state": "205"}]}
    openhab = FakeOpenHAB(data)
    item = Item(name="pv_forecast", label="PV-Prognose", type="Number:Power",
                state=State(value="0 W"), point="Forecast", property="Power")
    tool = _tool(openhab, FakeInventory({"pv_forecast": item}))

    r = tool(item_name="pv_forecast", start="now", end="+1d", resolution="auto")

    assert r["success"] is True
    assert r["unit"] == "W"
    assert r["max"] == {"time": "2026-12-14T09:00+01:00", "value": 205}
    assert openhab.calls == [("pv_forecast", "2026-12-13T19:30:00.000Z", "2026-12-14T19:30:00.000Z")]


def test_tool_unknown_or_hidden_item_is_not_queried(monkeypatch):
    monkeypatch.setattr(history, "get_timezone_aware_datetime", lambda: NOW)
    openhab = FakeOpenHAB({})
    tool = _tool(openhab, FakeInventory({}))
    r = tool(item_name="door_frontdoor_lock", start="-24h", end="now", resolution="auto")
    assert r["success"] is False
    assert openhab.calls == []


def test_tool_rejects_invalid_range(monkeypatch):
    monkeypatch.setattr(history, "get_timezone_aware_datetime", lambda: NOW)
    item = Item(name="x", type="Number")
    openhab = FakeOpenHAB({})
    tool = _tool(openhab, FakeInventory({"x": item}))
    assert tool(item_name="x", start="now", end="-1h", resolution="auto")["success"] is False
    assert tool(item_name="x", start="-40d", end="now", resolution="auto")["success"] is False
    assert openhab.calls == []
