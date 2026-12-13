"""Tests for server-side access control (read-only / hidden items)."""

from unittest.mock import Mock

from openhab_semantic_mcp.config import OpenHABConfig
from openhab_semantic_mcp.openhab_client import OpenHAB


def _group(name, parents=None):
    return {"name": name, "type": "Group", "metadata": {}, "parents": parents or []}


def _point(name, parents=None, read_only=False):
    return {
        "name": name,
        "type": "Switch",
        "state": "OFF",
        "metadata": {"semantics": {"value": "Point_Control", "config": {}}},
        "parents": parents or [],
        "stateDescription": {"readOnly": read_only},
    }


def _client(items, read_only=(), hidden=()):
    client = OpenHAB("http://localhost:8080", read_only_items=read_only, hidden_items=hidden)
    response = Mock()
    response.json.return_value = items
    client.session.get = Mock(return_value=response)
    return client


def _by_name(client):
    return {i.name: i for i in client.get_semantic_points()}


def test_no_configuration_changes_nothing():
    items = _by_name(_client([_point("lamp")]))
    assert items["lamp"].read_only is False


def test_read_only_by_item_name():
    items = _by_name(_client([_point("lock"), _point("lamp")], read_only={"lock"}))
    assert items["lock"].read_only is True
    assert items["lamp"].read_only is False


def test_read_only_inherited_from_nested_group():
    lock = _point("lock", parents=[_group("door", parents=[_group("entrance")])])
    items = _by_name(_client([lock], read_only={"entrance"}))
    assert items["lock"].read_only is True


def test_hidden_by_group_removes_item():
    secret = _point("alarm_arm", parents=[_group("alarm")])
    items = _by_name(_client([secret, _point("lamp")], hidden={"alarm"}))
    assert set(items) == {"lamp"}


def test_hidden_wins_over_read_only():
    items = _by_name(_client([_point("x")], read_only={"x"}, hidden={"x"}))
    assert items == {}


def test_state_description_read_only_is_kept():
    items = _by_name(_client([_point("sensor", read_only=True)]))
    assert items["sensor"].read_only is True


def test_config_parses_comma_separated_lists(monkeypatch):
    monkeypatch.setenv("OPENHAB_READ_ONLY_ITEMS", " door_frontdoor , garage ,")
    monkeypatch.setenv("OPENHAB_HIDDEN_ITEMS", "")
    cfg = OpenHABConfig(_env_file=None)
    assert cfg.read_only_item_set == {"door_frontdoor", "garage"}
    assert cfg.hidden_item_set == frozenset()
