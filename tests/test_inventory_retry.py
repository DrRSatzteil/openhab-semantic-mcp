"""Tests for loading the inventory when openHAB is not reachable at startup."""

from types import SimpleNamespace

import openhab_semantic_mcp.mcp_server as module
from openhab_semantic_mcp.mcp_server import RuntimeManager


class FakeOpenHAB:
    """openHAB client that fails a given number of times before returning items."""

    def __init__(self, failures: int = 0, items=None):
        self.failures = failures
        self.items = items if items is not None else [SimpleNamespace(name="light")]
        self.sse_running = False
        self.started_with = None
        self.updated_with = None

    def get_semantic_points(self):
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("Connection refused")
        return self.items

    def start_sse_listener(self, callback, item_names):
        self.sse_running = True
        self.started_with = item_names

    def update_sse_items(self, item_names):
        self.updated_with = item_names


class FakeInventory:
    def __init__(self):
        self.items = None

    def initialize_inventory(self, items):
        self.items = items


def test_load_inventory_starts_sse_listener_when_not_running():
    openhab = FakeOpenHAB()
    inventory = FakeInventory()

    assert RuntimeManager()._load_inventory(openhab, inventory) is True

    assert inventory.items == openhab.items
    assert openhab.started_with == ["light"]
    assert openhab.updated_with is None


def test_load_inventory_updates_running_sse_listener():
    openhab = FakeOpenHAB()
    openhab.sse_running = True
    inventory = FakeInventory()

    assert RuntimeManager()._load_inventory(openhab, inventory) is True

    assert openhab.updated_with == ["light"]
    assert openhab.started_with is None


def test_load_inventory_keeps_inventory_when_openhab_unreachable():
    openhab = FakeOpenHAB(failures=1)
    inventory = FakeInventory()

    assert RuntimeManager()._load_inventory(openhab, inventory) is False

    assert inventory.items is None
    assert openhab.sse_running is False


def test_load_inventory_keeps_inventory_when_no_items():
    openhab = FakeOpenHAB(items=[])
    inventory = FakeInventory()

    assert RuntimeManager()._load_inventory(openhab, inventory) is False
    assert inventory.items is None


def test_worker_retries_until_first_load_succeeds(monkeypatch):
    """openHAB down at startup: retry at the short interval, then start SSE."""
    monkeypatch.setattr(module, "INITIAL_LOAD_RETRY_SECONDS", 7)
    manager = RuntimeManager()
    openhab = FakeOpenHAB(failures=2)
    inventory = FakeInventory()
    waits = []

    def fake_wait(timeout):
        waits.append(timeout)
        # stop after the first wait at the regular interval
        return timeout == 15 * 60

    monkeypatch.setattr(manager._refresh_stop_event, "wait", fake_wait)

    loaded = manager._load_inventory(openhab, inventory)
    assert loaded is False

    manager._inventory_refresh_worker(openhab, inventory, 15, loaded)

    # one failure at startup, one failed retry, one successful retry
    assert waits == [7, 7, 15 * 60]
    assert inventory.items == openhab.items
    assert openhab.started_with == ["light"]


def test_update_sse_items_without_channel_keeps_items_for_reconnect():
    """During an SSE reconnect the new item list must not be lost."""
    from openhab_semantic_mcp.openhab_client import OpenHAB

    client = OpenHAB("http://openhab.invalid")
    client._item_names = ["old"]
    client._channel_id = None

    assert client.update_sse_items(["old", "new"]) is False
    assert client._item_names == ["old", "new"]
