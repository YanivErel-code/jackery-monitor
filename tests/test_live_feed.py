"""A cloud that keeps answering with an old snapshot is noticed in minutes."""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from live_feed import QUIET_S, UNCHANGED_S, LiveFeedMonitor
from tests.test_soc_provenance import monitor

SN = "MAIN"
START = 1_000_000.0


def props(op=484, **extra):
    return {"rb": 44, "ip": 0, "op": op, "bt": 260, "acov1": 1200, **extra}


def run(feed, start, seconds, *, op=484, pushing=False, moving=False, power=None, every=15):
    """Poll every 15 s, with a push every 4 s when `pushing`. Returns
    [(seconds since `start`, change)] for each change of state."""
    changes = []
    for second in range(int(seconds) + 1):
        now = start + second
        if pushing and second % 4 == 0:
            changes.append((second, feed.push(SN, now)))
        if second % every == 0:
            value = op + (second // every) % 7 if moving else op
            changes.append((second, feed.poll(SN, props(value), power_w=op if power is None else power, now=now)))
    return [(second, change) for second, change in changes if change is not None]


def steady(path=None):
    feed = LiveFeedMonitor(state_path=path)
    assert run(feed, START, 900, pushing=True, moving=True) == []
    return feed


def test_a_steady_battery_that_goes_silent_is_noticed_after_five_minutes():
    feed = steady()
    silent = START + 901
    changes = run(feed, silent, 900)
    assert len(changes) == 1 and changes[0][1] is True
    assert QUIET_S - 5 <= changes[0][0] <= QUIET_S + 30
    health = feed.health(SN)
    assert START + 895 <= health["stuck_since"] <= silent + 15
    assert health["last_real_ts"] == health["stuck_since"]


def test_a_push_without_a_changed_poll_keeps_the_feed_live():
    feed = steady()
    assert run(feed, START + 901, 3600, pushing=True) == []


def test_changing_polls_keep_the_feed_live_when_pushes_stop():
    # The push channel can be taken over by the phone app; polls still move.
    feed = steady()
    assert run(feed, START + 901, 3600, moving=True) == []
    assert feed.health(SN)["stuck_since"] is None


def test_missing_pushes_say_nothing_while_our_own_push_connection_is_down():
    feed = steady()
    out = [feed.poll(SN, props(), power_w=484, now=START + 901 + second, listening=False)
           for second in range(0, 900, 15)]
    assert True not in out
    # The slower rule still applies: a large load, unchanged for 20 minutes.
    later = [feed.poll(SN, props(), power_w=484, now=START + 1801 + second, listening=False)
             for second in range(0, 600, 15)]
    assert True in later


def test_any_changed_field_counts_as_a_live_reading():
    feed = steady()
    run(feed, START + 901, 240)
    feed.poll(SN, props(bt=261), power_w=484, now=START + 1150)
    assert run_same(feed, START + 1165, 270, bt=261) == []


def run_same(feed, start, seconds, **extra):
    out = [feed.poll(SN, props(**extra), power_w=484, now=start + s) for s in range(0, seconds + 1, 15)]
    return [change for change in out if change is not None]


def test_an_idle_battery_may_be_silent_for_hours():
    feed = steady()
    assert run(feed, START + 901, 6 * 3600, op=0) == []


def test_without_pushes_a_large_load_must_be_unchanged_for_twenty_minutes():
    feed = LiveFeedMonitor()
    changes = run(feed, START, 3600)
    assert [change for _, change in changes] == [True]
    assert changes[0][0] == UNCHANGED_S
    # The first poll may already have been old: no real reading was seen.
    assert feed.health(SN) == {"stuck_since": START, "last_real_ts": None}


def test_a_small_steady_load_without_pushes_is_not_a_freeze():
    feed = LiveFeedMonitor()
    assert run(feed, START, 3 * 3600, op=76) == []


def test_one_stray_push_does_not_end_the_freeze_but_a_steady_flow_does():
    feed = steady()
    run(feed, START + 901, 900)
    began = feed.health(SN)["stuck_since"]
    assert feed.push(SN, START + 2000) is None
    assert feed.health(SN) == {"stuck_since": began, "last_real_ts": START + 2000}
    # Single updates minutes apart, as when the cloud starts to catch up.
    for later in (2600, 3200, 3800):
        assert feed.push(SN, START + later) is None
    assert feed.health(SN)["stuck_since"] == began
    assert [feed.push(SN, START + 5000 + s) for s in (0, 4, 8)] == [None, None, False]
    assert feed.health(SN) == {"stuck_since": None, "last_real_ts": START + 5008}


def test_without_pushes_the_first_changed_poll_ends_the_freeze():
    feed = LiveFeedMonitor()
    run(feed, START, 1500)
    assert feed.poll(SN, props(500), power_w=500, now=START + 1515) is False


def test_an_unobserved_gap_starts_the_wait_over():
    # Paused or signed out for an hour: the silence was not watched.
    feed = steady()
    resumed = START + 901 + 3600
    first = [feed.poll(SN, props(908), power_w=484, now=resumed + second) for second in range(0, 285, 15)]
    assert True not in first
    # The same snapshot as before the gap must not count the gap as silence.
    feed = steady()
    held = props(480)
    feed.poll(SN, held, power_w=484, now=START + 910)
    late = [(second, feed.poll(SN, held, power_w=484, now=resumed + second)) for second in range(0, 900, 15)]
    assert next(second for second, change in late if change) >= QUIET_S


def test_a_restart_in_a_freeze_keeps_when_it_began(tmp_path):
    path = tmp_path / "live-feed.json"
    feed = steady(path)
    run(feed, START + 901, 900)
    began = feed.health(SN)
    feed.flush()
    restored = LiveFeedMonitor(state_path=path)
    assert restored.health(SN) == began
    assert run(restored, START + 1860, 600) == []       # still the same freeze
    assert restored.health(SN) == began
    # Only a fingerprint of the reading is saved, not the reading.
    assert set(json.loads(path.read_text())["feeds"][SN]) == {
        "digest", "last_event", "watched_from", "last_poll", "polls", "seen_live", "steady", "stuck_since"}


def test_a_restart_just_before_the_notice_still_counts_from_the_last_push(tmp_path):
    path = tmp_path / "live-feed.json"
    feed = steady(path)
    run(feed, START + 901, 200)
    feed.flush()
    restored = LiveFeedMonitor(state_path=path)
    changes = run(restored, START + 1120, 600, moving=False)
    assert [change for _, change in changes] == [True]
    assert restored.health(SN)["last_real_ts"] <= START + 916


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"version":1,"feeds":{"MAIN":{}}}',
                                  '{"version":1,"feeds":{"MAIN":{"digest":"x","last_event":"soon","watched_from":1,'
                                  '"last_poll":1,"polls":1,"seen_live":true,"steady":true,"stuck_since":null}}}'])
def test_damaged_saved_state_starts_over_without_a_false_notice(tmp_path, text):
    path = tmp_path / "live-feed.json"
    path.write_text(text)
    feed = LiveFeedMonitor(state_path=path)
    assert feed.health(SN) == {"stuck_since": None, "last_real_ts": None}
    assert feed.poll(SN, props(), power_w=484, now=START) is None


def test_devices_are_judged_separately_and_forgotten_on_an_account_change():
    feed = steady()
    run(feed, START + 901, 900)
    feed.poll("OTHER", props(5), power_w=5, now=START + 1800)
    assert feed.health("OTHER")["stuck_since"] is None
    feed.forget()
    assert feed.health(SN)["stuck_since"] is None


# ---- through the bridge -----------------------------------------------

@pytest.fixture
def bridge(isolated_data):
    import bridge
    import crypto_util

    importlib.reload(crypto_util)
    importlib.reload(bridge)
    return bridge


def test_the_bridge_reports_a_frozen_cloud_long_before_the_energy_proof(bridge, monkeypatch):
    clock = [START]
    monkeypatch.setattr(bridge.time, "time", lambda: clock[0])
    bridge.state.cloud_devices = [{"device_sn": SN, "model_code": 13}]
    bridge.state.cloud_client = SimpleNamespace(
        push_connected=True, pack_cache_by_sn={}, pack_cache_ts_by_sn={},
        pack_cache_source_by_sn={}, pack_cache_revision_by_sn={})
    for second in range(0, 900, 4):
        clock[0] = START + second
        bridge._merge_cloud_properties(SN, {"op": 480 + second % 9}, source="mqtt")
        if second % 16 == 0:
            bridge._merge_cloud_properties(SN, props(480 + second % 9), source="http")
    for second in range(900, 1300, 15):
        clock[0] = START + second
        bridge._merge_cloud_properties(SN, props(484), source="http")
    entry = bridge.merged_poll()["cloud"]["devices_telemetry"][SN]
    assert START + 890 <= entry["live_feed"]["stuck_since"] <= START + 916
    assert not entry["measurement_health"]["suspect"]
    # Charging decisions are left to the confirmed kind of freeze.
    assert "measurement_suspect" not in entry["telemetry"]
    assert bridge.merged_poll()["cloud"]["frozen_devices"] == []
    bridge._clear_device_caches()
    assert bridge.state.live_feed.health(SN)["stuck_since"] is None


def test_a_fault_in_the_check_never_stops_readings(bridge, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("fault")
    monkeypatch.setattr(bridge.state.live_feed, "poll", broken)
    monkeypatch.setattr(bridge.state.live_feed, "push", broken)
    bridge._merge_cloud_properties(SN, props(484), source="http")
    bridge._merge_cloud_properties(SN, {"op": 500}, source="mqtt")
    assert bridge.state.telemetry_by_sn[SN]["output_power_w"] == 500


# ---- through the monitor ----------------------------------------------

def stuck_cloud(**feed):
    telemetry = {"battery_percent": 44, "input_power_w": 0, "output_power_w": 484,
                 "ac_input_w": 0, "solar_input_w": 0}
    return {"state": "connected", "age_s": 1, "frozen_devices": [],
            "devices": [{"device_sn": SN, "model_code": 13}],
            "devices_telemetry": {SN: {"telemetry": telemetry, "ts": 1000,
                                       "measurement_health": {"suspect": False, "unchanged_since": 640},
                                       "live_feed": {"stuck_since": 615.0, "last_real_ts": 700.0, **feed}}}}


@pytest.fixture
def stuck_monitor(monitor):
    monitor.state.device = monitor.DeviceInfo("Test", "mock", 0, 13, SN, "portable")
    monitor.state.last_cloud_meta = stuck_cloud()
    monitor.state.last_status = stuck_cloud()["devices_telemetry"][SN]["telemetry"]
    monitor.state.connection_status = "connected"
    return monitor


def test_status_says_the_cloud_is_stuck_and_since_when(stuck_monitor):
    status = stuck_monitor.serialize_status()
    assert status["data_stuck"] == {"since": 615.0, "last_real_ts": 700.0}
    assert status["connection_status"] == "error"
    assert status["connection_error"].startswith("Jackery's cloud is stuck. Last real reading ")


def test_live_readings_carry_no_notice(stuck_monitor):
    stuck_monitor.state.last_cloud_meta = stuck_cloud(stuck_since=None)
    status = stuck_monitor.serialize_status()
    assert status["data_stuck"] is None and status["connection_status"] == "connected"


def test_a_confirmed_freeze_uses_the_earlier_start(stuck_monitor):
    cloud = stuck_cloud()
    cloud["devices_telemetry"][SN]["measurement_health"] = {"suspect": True, "unchanged_since": 640}
    stuck_monitor.state.last_cloud_meta = cloud
    assert stuck_monitor._data_stuck(SN) == {"since": 615.0, "last_real_ts": 700.0}
    # Confirmed only by the energy proof, with no feed evidence at all.
    cloud["devices_telemetry"][SN]["live_feed"] = {"stuck_since": None, "last_real_ts": None}
    assert stuck_monitor._data_stuck(SN) == {"since": 640.0, "last_real_ts": 640.0}


def test_old_readings_are_set_aside_and_kept_out_of_learning(stuck_monitor):
    energy = stuck_monitor.state.energy
    for ts in range(480, 961, 60):
        energy.record(SN, ts, 0, 484, 44)
    stuck_monitor._sync_measurement_quality(1000)
    with energy._conn() as c:
        kept = [row[0] for row in c.execute("SELECT bucket FROM samples ORDER BY bucket")]
        assert max(kept) < 600
        assert tuple(c.execute("SELECT start_ts,end_ts,status FROM measurement_incidents").fetchone()) == (
            600, 1020, "quarantined")
        assert tuple(c.execute("SELECT start_ts,end_ts,status FROM learning_exclusions").fetchone()) == (
            600, 1020, "excluded")
        assert c.execute("SELECT COUNT(*) FROM measurement_quarantine WHERE table_name='samples'").fetchone()[0] > 0
    # Undo brings the rows back unchanged.
    energy.restore_measurements(SN, 600)
    with energy._conn() as c:
        assert max(row[0] for row in c.execute("SELECT bucket FROM samples")) >= 900


def test_one_freeze_stays_one_incident_when_it_is_confirmed_later(stuck_monitor):
    stuck_monitor._sync_measurement_quality(1000)
    cloud = stuck_cloud()
    cloud["devices_telemetry"][SN]["measurement_health"] = {"suspect": True, "unchanged_since": 100}
    stuck_monitor.state.last_cloud_meta = cloud
    stuck_monitor._sync_measurement_quality(5000)
    with stuck_monitor.state.energy._conn() as c:
        assert [tuple(r) for r in c.execute("SELECT start_ts,end_ts FROM measurement_incidents")] == [(600, 5040)]
    stuck_monitor.state.last_cloud_meta = stuck_cloud(stuck_since=None)
    stuck_monitor._sync_measurement_quality(5060)
    assert stuck_monitor.state.stuck_synced == {}


async def test_the_poll_loop_stores_nothing_while_stuck_but_still_checks_rules(stuck_monitor, monkeypatch):
    m = stuck_monitor
    cloud = stuck_cloud()
    telemetry = cloud["devices_telemetry"][SN]["telemetry"]
    m.state.client = SimpleNamespace(is_connected=True, device_info=m.state.device,
                                     poll=AsyncMock(return_value={**telemetry, "_cloud": cloud}),
                                     last_status={"cloud": cloud})
    recorded, evaluated = [], []
    monkeypatch.setattr(m.state.energy, "record", lambda *a, **k: recorded.append(a))
    monkeypatch.setattr(m.state.automation, "evaluate",
                        AsyncMock(side_effect=lambda soc, **k: evaluated.append(soc) or []))

    async def stop(*_a, **_k):
        raise m.asyncio.CancelledError
    monkeypatch.setattr(m.asyncio, "sleep", stop)
    with pytest.raises(m.asyncio.CancelledError):
        await m.poll_loop()
    assert recorded == []
    assert list(m.state.history) == []          # nor on the live chart
    assert evaluated and evaluated[0][SN] == 44


def test_a_full_charge_does_not_take_a_stuck_feed_for_quiet_packs(stuck_monitor):
    m, now, packs = stuck_monitor, 50_000.0, [{"deviceSn": "PACK", "rb": 60}]
    m.state.energy.record_battery_packs(SN, packs, ts=int(now - m.full_charge.PACK_QUIET_S - 60))
    assert m._full_charge_run_watch(SN, {"started_ts": 1.0}, now) == (None, None)
    m.state.last_cloud_meta = stuck_cloud(stuck_since=None)
    assert m._full_charge_run_watch(SN, {"started_ts": 1.0}, now)[0] == now - m.full_charge.PACK_QUIET_S - 60


def test_the_overview_and_the_phone_summary_lead_with_the_stuck_cloud(stuck_monitor):
    assert stuck_monitor.api_v2_overview(SN)["headline"]["state"] == "data_stuck"
    summary = stuck_monitor.api_app_summary()
    assert summary["headline"]["title"].startswith("Jackery's cloud is stuck. Last real reading")
    assert summary["connection"] == "error"
