"""When the bridge stops answering, the app says so instead of showing the last
reading as if it were live."""

from __future__ import annotations

import importlib

import pytest

import alerts
import live_feed
from device_client import BridgeDeviceClient, DeviceInfo
from energy_db import EnergyDB

NOW = 1_800_000_000.0


@pytest.fixture()
def monitor(isolated_data, monkeypatch):
    monkeypatch.setenv("BACKEND", "mock")
    import energy_db
    monkeypatch.setattr(energy_db, "EnergyDB", lambda: EnergyDB(str(isolated_data / "test-energy.db")))
    import server
    module = importlib.reload(server)
    module.state.client = BridgeDeviceClient("127.0.0.1", 1)
    module.state.client._connected = True
    module.state.connection_status = "connected"
    module.state.device = DeviceInfo(name="Explorer", address="", rssi=0, model_code=13, device_sn="MAIN",
                                      device_type="portable")
    module.state.last_status = {"battery_percent": 41, "output_power_w": 491}
    module.state.last_update_ts = NOW
    clock = {"now": NOW}
    monkeypatch.setattr(module.time, "time", lambda: clock["now"])
    module.clock = clock
    return module


def test_a_missed_poll_or_two_is_no_outage(monitor):
    monitor.clock["now"] = NOW + live_feed.QUIET_S - 1
    status = monitor.serialize_status()
    assert (status["connection_status"], status["data_stuck"]) == ("connected", None)


def test_old_readings_are_shown_as_old(monitor):
    monitor.clock["now"] = NOW + live_feed.QUIET_S
    status = monitor.serialize_status()
    assert status["connection_status"] == "error"
    assert status["connection_error"].startswith("No live readings since ")
    assert status["data_stuck"] == {"since": NOW, "last_real_ts": NOW, "cause": "no_readings"}


def test_the_headline_and_the_phone_alert_say_it(monitor):
    monitor.clock["now"] = NOW + 19 * 3600
    summary = monitor.api_app_summary()
    assert summary["headline"]["state"] == "data_stuck"
    assert summary["headline"]["tone"] == "alert"
    assert summary["headline"]["title"].startswith("No live readings since ")
    assert "cloud is stuck" not in summary["headline"]["title"]
    found = alerts.conditions(monitor._alert_facts(summary), alerts.default_config())["offline"]
    assert found.title == "No live data from the battery"
    assert "No live readings since " in found.message
    # 15 minutes after the last reading, as the setting says.
    assert live_feed.QUIET_S + found.delay_s == 15 * 60


def test_when_the_cloud_was_stuck_before_contact_was_lost_the_older_time_counts(monitor):
    monitor.state.last_cloud_meta = {"devices_telemetry": {"MAIN": {
        "live_feed": {"stuck_since": NOW - 900, "last_real_ts": NOW - 1200}}}}
    assert monitor.serialize_status()["data_stuck"] == {"since": NOW - 900, "last_real_ts": NOW - 1200}
    monitor.clock["now"] = NOW + live_feed.QUIET_S
    assert monitor.serialize_status()["data_stuck"] == {
        "since": NOW - 900, "last_real_ts": NOW - 1200, "cause": "no_readings"}


async def test_open_pages_are_told_once_when_readings_stop_and_when_they_return(monitor, monkeypatch):
    sent = []

    async def broadcast_status(kind):
        sent.append((kind, monitor.serialize_status()["connection_status"]))
    monkeypatch.setattr(monitor, "broadcast_status", broadcast_status)
    await monitor._tell_pages_about_readings()
    assert sent == []
    monitor.clock["now"] = NOW + live_feed.QUIET_S
    await monitor._tell_pages_about_readings()
    await monitor._tell_pages_about_readings()
    assert sent == [("status", "error")]
    monitor.state.last_update_ts = monitor.clock["now"]
    await monitor._tell_pages_about_readings()
    assert sent == [("status", "error"), ("status", "connected")]


async def test_the_poll_loop_itself_notices_a_bridge_that_does_not_answer(monitor, monkeypatch):
    told = []

    class Over(Exception):
        pass

    async def tell():
        told.append(monitor._no_readings(monitor.time.time()) is not None)

    async def sleep(_):
        raise Over
    monitor.clock["now"] = NOW + live_feed.QUIET_S
    monkeypatch.setattr(monitor, "_tell_pages_about_readings", tell)
    monkeypatch.setattr(monitor.asyncio, "sleep", sleep)
    with pytest.raises(Over):
        await monitor.poll_loop()
    assert told == [True]


def test_before_the_first_reading_nothing_is_claimed(monitor):
    monitor.state.last_update_ts = None
    monitor.clock["now"] = NOW + 86400
    assert monitor._no_readings(monitor.clock["now"]) is None
