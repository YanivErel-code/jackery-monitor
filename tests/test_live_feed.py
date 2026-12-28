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


def test_a_freeze_that_ends_on_an_idle_battery_ends_with_its_first_report():
    # An idle battery reports once in a few minutes, never several in a row.
    feed = steady()
    run(feed, START + 901, 900)
    assert feed.push(SN, START + 2000) is None
    assert feed.poll(SN, props(0), power_w=0, now=START + 2005) is False


def test_changed_polls_end_a_freeze_while_our_push_connection_is_down():
    feed = steady()
    run(feed, START + 901, 900)
    assert feed.poll(SN, props(500), power_w=500, now=START + 1815, listening=False) is False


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


def test_a_confirmed_freeze_without_feed_evidence_still_has_a_start(stuck_monitor):
    cloud = stuck_cloud()
    cloud["devices_telemetry"][SN]["measurement_health"] = {"suspect": True, "unchanged_since": 640}
    stuck_monitor.state.last_cloud_meta = cloud
    assert stuck_monitor._data_stuck(SN) == {"since": 615.0, "last_real_ts": 700.0}
    # Confirmed only by the energy proof, with no feed evidence at all.
    cloud["devices_telemetry"][SN]["live_feed"] = {"stuck_since": None, "last_real_ts": None}
    assert stuck_monitor._data_stuck(SN) == {"since": 640.0, "last_real_ts": 640.0}


async def test_the_poll_loop_goes_on_for_the_planner_and_the_rules_while_stuck(stuck_monitor, monkeypatch):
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
    assert len(recorded) == 1                   # as before the notice existed
    assert list(m.state.history) == []          # but not drawn as live
    assert evaluated and evaluated[0][SN] == 44


def test_the_overview_and_the_phone_summary_lead_with_the_stuck_cloud(stuck_monitor):
    assert stuck_monitor.api_v2_overview(SN)["headline"]["state"] == "data_stuck"
    summary = stuck_monitor.api_app_summary()
    assert summary["headline"]["title"].startswith("Jackery's cloud is stuck. Last real reading")
    assert summary["connection"] == "error"


# ---- what happens to the readings -------------------------------------

def rows(energy, query, *args):
    with energy._conn() as c:
        return [tuple(row) for row in c.execute(query, args)]


def buckets(energy):
    return [row[0] for row in rows(energy, "SELECT bucket FROM samples ORDER BY bucket")]


def incidents(energy):
    return rows(energy, "SELECT start_ts,end_ts,status FROM measurement_incidents ORDER BY start_ts")


def confirm(cloud, unchanged_since=640):
    cloud["devices_telemetry"][SN]["measurement_health"] = {"suspect": True, "unchanged_since": unchanged_since}
    return cloud


@pytest.fixture
def recorded(stuck_monitor):
    for ts in range(300, 1201, 60):
        stuck_monitor.state.energy.record(SN, ts, 0, 484, 44)
        stuck_monitor.state.energy.record(SN, ts + 30, 0, 484, 44)
    return stuck_monitor


def test_the_planner_sees_the_same_readings_with_and_without_the_notice(recorded):
    energy = recorded.state.energy
    before = energy.planning_evidence(SN, now_ts=1200)
    assert len(before["power"]) >= 10
    recorded._sync_measurement_quality(1190)
    assert energy.planning_evidence(SN, now_ts=1200) == before
    # Nor may the end of the freeze change it, until nothing looks back that far.
    recorded.state.last_cloud_meta = stuck_cloud(stuck_since=None)
    for later in (1260, 3000, 1200 + 9000):
        recorded._sync_measurement_quality(later)
        assert energy.planning_evidence(SN, now_ts=1200) == before
    assert incidents(energy) == []


def test_the_wait_is_longer_than_the_planner_looks_back(monitor):
    # Two hours, half an hour of slack and two minutes (planning_evidence).
    energy = monitor.state.energy
    now = 100_000
    for back in (monitor.FROZEN_SETTLE_S, monitor.FROZEN_SETTLE_S + 60):
        energy.record(SN, now - back, 0, 484, 44)
    assert energy.planning_evidence(SN, now_ts=now)["cumulative_power"] == []


def test_learning_skips_the_freeze_at_once_and_its_readings_go_later(recorded):
    energy = recorded.state.energy
    recorded._sync_measurement_quality(1000)
    assert rows(energy, "SELECT start_ts,end_ts,status FROM learning_exclusions") == [(600, 1020, "excluded")]
    assert max(buckets(energy)) == 1200
    recorded.state.last_cloud_meta = stuck_cloud(stuck_since=None)
    recorded._sync_measurement_quality(1020 + recorded.FROZEN_SETTLE_S - 60)
    assert incidents(energy) == []
    recorded._sync_measurement_quality(1020 + recorded.FROZEN_SETTLE_S)
    assert incidents(energy) == [(600, 1020, "quarantined")]
    assert buckets(energy) == [300, 360, 420, 480, 540, 1020, 1080, 1140, 1200]
    energy.restore_measurements(SN, 600)
    assert buckets(energy) == list(range(300, 1201, 60))
    recorded._sync_measurement_quality(1020 + recorded.FROZEN_SETTLE_S + 600)
    assert incidents(energy) == [(600, 1020, "restored")]


def test_a_monitor_restart_in_a_freeze_continues_the_noted_period(recorded):
    recorded._sync_measurement_quality(1000)
    recorded.state.stuck_synced.clear()
    recorded._sync_measurement_quality(1100)
    assert rows(recorded.state.energy, "SELECT start_ts,end_ts FROM frozen_periods") == [(600, 1140)]


def test_a_confirmed_freeze_is_set_aside_at_once_as_one_incident(recorded):
    energy = recorded.state.energy
    recorded._sync_measurement_quality(1000)
    recorded.state.last_cloud_meta = confirm(stuck_cloud(), unchanged_since=400)
    recorded._sync_measurement_quality(1060)
    assert incidents(energy) == [(600, 1080, "quarantined")]
    assert rows(energy, "SELECT * FROM frozen_periods") == []
    # A restart, and a detector that has another idea of the start.
    recorded.state.stuck_synced.clear()
    recorded.state.last_cloud_meta = confirm(stuck_cloud(stuck_since=None), unchanged_since=400)
    recorded._sync_measurement_quality(1130)
    assert incidents(energy) == [(600, 1140, "quarantined")]
    assert 540 in buckets(energy)
    assert energy.restore_measurements(SN, 600)["restored_rows"] > 0


def test_a_freeze_that_is_no_longer_confirmed_is_noted_from_there(recorded):
    energy = recorded.state.energy
    recorded.state.last_cloud_meta = confirm(stuck_cloud())
    recorded._sync_measurement_quality(1000)
    recorded.state.last_cloud_meta = stuck_cloud()
    recorded._sync_measurement_quality(1190)
    assert rows(energy, "SELECT start_ts,end_ts FROM frozen_periods") == [(1020, 1200)]
    recorded.state.last_cloud_meta = stuck_cloud(stuck_since=None)
    recorded._sync_measurement_quality(1200 + recorded.FROZEN_SETTLE_S)
    assert incidents(energy) == [(600, 1020, "quarantined"), (1020, 1200, "quarantined")]
    energy.restore_measurements(SN, 1020)
    energy.restore_measurements(SN, 600)
    assert buckets(energy) == list(range(300, 1201, 60))


def test_readings_a_person_restored_are_left_alone_for_the_rest_of_the_freeze(recorded):
    energy = recorded.state.energy
    recorded.state.last_cloud_meta = confirm(stuck_cloud())
    recorded._sync_measurement_quality(1000)
    energy.restore_measurements(SN, 600)
    recorded._sync_measurement_quality(1070)
    recorded._sync_measurement_quality(1190)
    assert incidents(energy) == [(600, 1020, "restored")]
    assert buckets(energy) == list(range(300, 1201, 60))


def test_settling_leaves_an_incident_marked_by_hand_as_it_is(recorded):
    energy = recorded.state.energy
    recorded._sync_measurement_quality(1190)
    energy.quarantine_measurements(SN, 720, 840, reason="by hand")
    recorded.state.last_cloud_meta = stuck_cloud(stuck_since=None)
    recorded._sync_measurement_quality(1200 + recorded.FROZEN_SETTLE_S)
    assert [row[:2] for row in incidents(energy)] == [(600, 720), (720, 840), (840, 1200)]
    for start in (720, 840, 600):
        energy.restore_measurements(SN, start)
    assert buckets(energy) == list(range(300, 1201, 60))


def test_a_failure_to_mark_readings_never_stops_the_poll_loop(recorded, monkeypatch):
    def broken(*_args, **_kwargs):
        raise ValueError("quarantined history changed; refusing to discard new values")
    for name in ("note_frozen_period", "quarantine_frozen_period", "settle_frozen_periods"):
        monkeypatch.setattr(recorded.state.energy, name, broken)
    recorded._sync_measurement_quality(1000)
    recorded.state.last_cloud_meta = confirm(stuck_cloud())
    recorded._sync_measurement_quality(1100)
