"""Czas ostatniego udanego pobrania cen paliw (encja last_ok dla monitora)."""
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

from fuel_tracker import db as dbm
from fuel_tracker import import_status, prices, publisher

T1 = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 1, 1, 14, 0, tzinfo=timezone.utc)


def _conn(tmp_path):
    conn = dbm.get_conn(str(tmp_path / "f.db"))
    dbm.migrate(conn)
    return conn


def test_success_is_stored_and_survives_failure(tmp_path):
    conn = _conn(tmp_path)
    import_status.record(conn, now=T1)
    status = import_status.record(conn, "brak cen", now=T2)
    assert status["last_ok"] == T1.isoformat()
    assert status["last_ok_attrs"] == {
        "last_attempt": T2.isoformat(), "last_error": "brak cen"}


def test_refresh_without_prices_is_not_success(tmp_path, monkeypatch):
    monkeypatch.setattr(prices, "fetch_region_prices", lambda region: {})
    fetched, status = import_status.refresh(_conn(tmp_path), "mazowieckie")
    assert fetched == {}
    assert status["last_ok"] is None
    assert status["last_ok_attrs"]["last_error"] == "brak cen"


def test_refresh_with_prices_is_success(tmp_path, monkeypatch):
    monkeypatch.setattr(prices, "fetch_region_prices",
                        lambda region: {"PB95": 6.0})
    fetched, status = import_status.refresh(_conn(tmp_path), "mazowieckie")
    assert fetched == {"PB95": 6.0}
    assert status["last_ok"] is not None
    assert status["last_ok_attrs"]["last_error"] is None


def test_refresh_exception_reports_only_type(tmp_path, monkeypatch):
    def boom(region):
        raise ValueError("secret url")
    monkeypatch.setattr(prices, "fetch_region_prices", boom)
    fetched, status = import_status.refresh(_conn(tmp_path), "mazowieckie")
    assert fetched == {}
    assert status["last_ok_attrs"]["last_error"] == "ValueError"


def test_status_waits_for_connect_and_survives_value_publish():
    pub = publisher.MQTTPublisher("localhost", 1883, "", "",
                                  device_name="AutoA")
    pub._client = MagicMock()
    pub.publish_import_status(
        {"last_ok": None, "last_ok_attrs": {"last_error": "brak cen"}})
    assert not pub._client.publish.called

    pub._on_connect(pub._client, None, None, 0)
    pub.publish_for_vehicle("fuel_tracker", "AutoA", {})

    args = {c.args[0]: c.args[1] for c in pub._client.publish.call_args_list}
    disc = json.loads(args["homeassistant/sensor/fuel_tracker/last_ok/config"])
    assert disc["default_entity_id"] == "sensor.fuel_tracker_last_ok"
    assert disc["device_class"] == "timestamp"
    assert disc["device"]["identifiers"] == ["fuel_tracker"]
    assert args["fuel_tracker/sensors/last_ok/state"] == "None"
    assert json.loads(args["fuel_tracker/sensors/last_ok/attributes"]) == {
        "last_error": "brak cen"}


def test_status_discovery_follows_active_vehicle_name():
    pub = publisher.MQTTPublisher("localhost", 1883, "", "",
                                  device_name="AutoA")
    pub._client = MagicMock()
    pub._on_connect(pub._client, None, None, 0)
    pub.publish_import_status({"last_ok": None, "last_ok_attrs": {}})

    pub.publish_for_vehicle("fuel_tracker", "AutoB", {})

    args = {c.args[0]: c.args[1] for c in pub._client.publish.call_args_list}
    disc = json.loads(args["homeassistant/sensor/fuel_tracker/last_ok/config"])
    assert disc["device"]["name"] == "AutoB"
