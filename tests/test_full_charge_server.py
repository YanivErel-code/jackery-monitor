"""Periodic full charge in the server: the plug hand-over, the car hold, the
settings, history and what the pages show."""
from __future__ import annotations

import asyncio
import importlib
import json
from unittest.mock import AsyncMock

import pytest

NOW = 1_790_000_000
SUNRISE = NOW + 8 * 3600      # the forecast below turns sunlit eight hours from now


@pytest.fixture()
def monitor(isolated_data, monkeypatch):
    monkeypatch.setenv("BACKEND", "mock")
    monkeypatch.setenv("JACKERY_DB", str(isolated_data / "energy.db"))
    for name in ("crypto_util", "location", "smart_charge", "cost", "energy_db", "full_charge"):
        importlib.reload(importlib.import_module(name))
    import server
    mod = importlib.reload(server)
    monkeypatch.setattr(mod.time, "time", lambda: NOW)
    mod.state.device = mod.DeviceInfo("Test", "cloud", 0, 13, "MAIN", "portable")
    mod.state.last_status = {"battery_percent": 90, "soc_source_ts": NOW - 1, "soc_source": "mqtt"}
    mod.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 90} for i in range(5)]
    mod.state.battery_pack_meta_by_sn["MAIN"] = {"fetched_at": NOW - 1, "source": "mqtt", "stale": False}
    mod.state.energy.upsert_device("MAIN", "Test", 13, "5000 Plus")
    mod.smart_charge.set_config({"mode": "active", "kasa_device_host": "test-plug",
                                 "target_sunrise_soc_pct": 32, "max_on_duration_minutes": 60,
                                 "full_charge_enabled": True, "full_charge_every_months": 3},
                                device_sn="MAIN")
    monkeypatch.setattr(mod.device_location, "get", lambda: {"latitude": 1, "longitude": 2,
                                                             "utc_offset_seconds": 0})
    weather = {"hourly": [{"ts": NOW, "ghi_w_m2": 500, "cloud_cover_pct": 0}],
               "fetched_at": NOW - 30, "utc_offset_seconds": 0}
    monkeypatch.setattr(mod.weather_client, "fetch_irradiance", AsyncMock(return_value=weather))
    monkeypatch.setattr(mod.state.energy, "history", lambda *a, **kw: [])
    mod.forecast = {"ready": True, "charge_efficiency": 0.9, "forecast": [
        {"ts": NOW + 3600 * (h + 1), "duration_h": 1, "solar_w": 0 if h < 8 else 300,
         "load_w": 500, "predicted_soc": 89 - h * 0.5} for h in range(30)]}
    monkeypatch.setattr(mod.forecaster, "build_forecast", lambda **kw: mod.forecast)
    monkeypatch.setattr(mod, "_update_daily_summary", AsyncMock())
    mod.toggle = AsyncMock()
    monkeypatch.setattr(mod.kasa_client, "set_state", mod.toggle)
    # The planner itself is covered elsewhere: here it wants the plug off and
    # gives back the remaining duration budget it was handed.
    mod.planner_calls = []

    def planner(**kwargs):
        mod.planner_calls.append(kwargs)
        return mod.smart_charge.Plan(
            action=mod.planner_action, reason="AC not needed; reserve and sunrise target are covered",
            mode="active", decided_at=NOW, sunrise_ts=SUNRISE, trajectory_validated=True,
            planned_intervals=[], remaining_charge_seconds=0, warnings=["planner warning"])

    mod.planner_action = "off"
    monkeypatch.setattr(mod.smart_charge, "compute_plan", planner)
    return mod


def add_minutes(mod, start, count, main=100, ac_w=0, packs=100, solar_w=None, input_w=None, clear=True):
    with mod.state.energy._conn() as c:
        for i in range(count):
            ts = start + i * 60
            c.execute("INSERT OR REPLACE INTO samples (device_sn, bucket, last_battery_pct, last_ac_input_w,"
                      " last_solar_w, last_input_w) VALUES ('MAIN', ?, ?, ?, ?, ?)",
                      (ts, main, ac_w, solar_w, input_w))
            if i % 5 == 0 and packs is not None:
                for p in range(5):
                    c.execute("INSERT OR REPLACE INTO battery_packs (ts, parent_sn, pack_sn, soc_pct)"
                              " VALUES (?, 'MAIN', ?, ?)", (ts, f"PACK-{p}", packs))
    if clear:
        mod._FULL_CHARGE_SCAN.clear()


def advance(mod, monkeypatch, ts):
    """Move the clock, with fresh telemetry at the new time."""
    monkeypatch.setattr(mod.time, "time", lambda: ts)
    mod.state.last_status["soc_source_ts"] = ts - 1
    mod.state.battery_pack_meta_by_sn["MAIN"]["fetched_at"] = ts - 1


def state_file(mod):
    return mod.full_charge.load_state("MAIN")


# ---------- the plug ----------
async def test_due_grid_full_charge_takes_the_plug_as_one_run_outside_the_budget(monitor):
    # Never full in history -> due; far too much to do before sunrise -> now.
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on"
    assert plan.reason.startswith("full charge: charging to 100% to balance the packs")
    assert plan.full_charge["state"] == "charging"
    assert plan.remaining_charge_seconds is None          # the 60-minute budget does not apply
    assert plan.warnings == [] and plan.plan_feasible is True
    assert len(plan.planned_intervals) == 1 and plan.planned_intervals[0]["start"] == NOW
    monitor.toggle.assert_awaited_once_with("test-plug", True)
    assert state_file(monitor)["run"]["started_ts"] == NOW
    snapshot = monitor.state.energy.smart_charge_decision_inputs("MAIN", NOW)
    assert snapshot["full_charge"]["state"] == "charging"


async def test_a_running_full_charge_ignores_the_planner_until_full(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    for minutes in (5, 300, 600):
        advance(monitor, monkeypatch, NOW + minutes * 60)
        plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
        assert plan.action == "on", minutes
    assert [call.args for call in monitor.toggle.await_args_list] == [("test-plug", True)] * 4
    assert state_file(monitor)["run"]["started_ts"] == NOW


async def test_the_run_ends_the_moment_the_battery_is_full_and_the_planner_takes_over(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.reason.startswith("full charge done: the battery reached 100%")
    assert plan.full_charge["state"] == "idle" and plan.full_charge["due"] is False
    assert monitor.toggle.await_args_list[-1].args == ("test-plug", False)
    entry = state_file(monitor)
    assert entry["run"] is None and entry["completed_ts"] == NOW + 3600
    assert entry["ended_ts"] == NOW + 3600 + 240
    advance(monitor, monkeypatch, NOW + 3600 + 540)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.reason.startswith("AC not needed")


async def test_the_car_waits_until_the_plug_has_confirmed_off_after_a_full_charge(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    # A page (or the excess-solar tick) sees the full moment first: the run
    # is done, but the grid plug is still on, so the car still waits.
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "idle" and status["completed_ts"] == NOW + 3600
    assert state_file(monitor)["run"] is not None
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 100)[0] is True
    # The OFF fails (the plug still reports on): the car keeps waiting.
    monitor.toggle.return_value = {"is_on": True}
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and state_file(monitor)["run"] is not None
    assert monitor._full_charge_car_hold("MAIN") is not None
    # Confirmed OFF on the next tick: the run ends and the car is free.
    monitor.toggle.return_value = {"is_on": False}
    advance(monitor, monkeypatch, NOW + 3600 + 540)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and state_file(monitor)["run"] is None
    assert monitor._full_charge_car_hold("MAIN") is None
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 100)[0] is False


async def test_the_duration_budget_counts_from_the_end_of_the_full_charge(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    since = []
    real = monitor._smart_charge_elapsed_on_seconds
    monkeypatch.setattr(monitor, "_smart_charge_elapsed_on_seconds",
                        lambda sn, since_ts=None, **kw: since.append(kw["since"]) or real(sn, **kw))
    advance(monitor, monkeypatch, NOW + 3600 + 600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert since[-1] == NOW + 3600 + 240


async def test_a_run_that_cannot_reach_full_stops_and_waits_a_week(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    limit = monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"])
    advance(monitor, monkeypatch, NOW + limit + 1)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and "could not reach 100%" in plan.reason
    assert plan.full_charge["state"] == "could_not_finish"
    entry = state_file(monitor)
    assert entry["run"] is None and entry["failed_ts"] == NOW + limit + 1
    # Activity and alerts say so; the car is no longer held.
    events = monitor._full_charge_events("MAIN", NOW + limit + 2)
    assert events[-1]["title"] == "Full charge stopped: could not reach 100%"
    assert monitor._full_charge_car_hold("MAIN") is None
    # A day later the plan is left to the planner.
    advance(monitor, monkeypatch, NOW + limit + 86400)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "could_not_finish"


async def test_a_laundry_hold_pauses_the_run_and_it_carries_on_after(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    context = {"blocked_now": True, "timing_uncertain": True, "charge_not_before_ts": None,
               "expected_finish_ts": None}
    monkeypatch.setattr(monitor.lg_thinq, "planning_context", lambda cfg, now_ts: dict(context))
    monkeypatch.setattr(monitor.lg_thinq, "block_reason", lambda cfg: "LG 240 V interlock: Dryer is ON")
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and state_file(monitor)["run"] is not None
    monkeypatch.setattr(monitor.lg_thinq, "planning_context", lambda cfg, now_ts: None)
    monkeypatch.setattr(monitor.lg_thinq, "block_reason", lambda cfg: None)
    advance(monitor, monkeypatch, NOW + 1200)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and state_file(monitor)["run"]["started_ts"] == NOW


async def test_turning_the_setting_off_ends_the_run_at_once(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.reason.startswith("AC not needed")
    assert plan.full_charge["state"] == "idle" and state_file(monitor)["run"] is None
    assert monitor._full_charge_car_hold("MAIN") is None


async def test_nothing_changes_while_the_setting_is_off(monitor):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.reason == "AC not needed; reserve and sunrise target are covered"
    assert plan.remaining_charge_seconds == 0
    assert state_file(monitor)["run"] is None


async def test_solar_first_leaves_the_plug_to_the_planner(monitor):
    for hour in monitor.forecast["forecast"][12:16]:
        hour["predicted_soc"] = 100.0
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "waiting_for_sun"
    assert "waiting for the sun on" in plan.reason
    assert state_file(monitor)["run"] is None
    assert monitor._full_charge_car_hold("MAIN") is not None


async def test_a_learned_ceiling_below_100_still_runs_on_the_grid(monitor):
    monitor.forecast["charge_ceiling_pct"] = 78.0
    for hour in monitor.forecast["forecast"][12:16]:
        hour["predicted_soc"] = 100.0            # the sun is not trusted with a low ceiling
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and plan.full_charge["state"] == "charging"
    assert state_file(monitor)["run"]["started_ts"] == NOW


async def test_test_mode_is_a_dry_run_that_shows_what_it_would_do(monitor, monkeypatch):
    # Decision 5: no run, no plug, no car hold; the pages may show the run
    # it would make.
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "test"},
                                    device_sn="MAIN")
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "scheduled"
    assert plan.full_charge["dry_run"] is True and plan.full_charge["starts_ts"] == NOW
    assert "full charge due: would charge to 100% from" in plan.reason
    assert plan.reason.endswith("(test mode: nothing is switched)")
    monitor.toggle.assert_not_awaited()
    assert state_file(monitor)["run"] is None
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "scheduled" and status["dry_run"] is True
    assert monitor._full_charge_car_hold("MAIN") is None
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90)[0] is False
    # Waiting for the sun is a dry run too: shown, the car not held.
    for hour in monitor.forecast["forecast"][12:16]:
        hour["predicted_soc"] = 100.0
    advance(monitor, monkeypatch, NOW + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "waiting_for_sun" and plan.full_charge["dry_run"] is True
    assert monitor._full_charge_car_hold("MAIN") is None
    assert state_file(monitor)["sun_wait_ts"] is None


async def test_a_scheduled_full_charge_adds_its_block_and_reason(monitor):
    # Recently full enough that only a top-up is needed: it ends at sunrise.
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 1},
                                    device_sn="MAIN")
    add_minutes(monitor, NOW - 40 * 86400, 2)
    monitor.state.last_status["battery_percent"] = 99
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 99} for i in range(5)]
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "scheduled"
    start = plan.full_charge["starts_ts"]
    assert NOW < start < SUNRISE
    assert plan.planned_intervals[-1]["start"] == int(start)
    assert plan.planned_intervals[-1]["end"] == pytest.approx(SUNRISE, abs=2)
    assert "full charge due: charging to 100% from" in plan.reason


def test_a_full_charge_run_is_never_carried_forward_as_a_planner_interval(monitor):
    snapshot = {"version": 1, "capacity_wh": 30240, "config": monitor.smart_charge.get_config("MAIN"),
                "schedule_projection": {"trajectory_validated": True, "schedule_policy": "overnight_first_v1"},
                "planned_intervals": [{"start": NOW - 60, "end": NOW + 1800}],
                "full_charge": {"state": "charging"}}
    monitor.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": NOW - 60, "mode": "active", "action": "on", "sunrise_ts": SUNRISE},
        executed=True, input_snapshot=snapshot)
    cfg = monitor.smart_charge.get_config("MAIN")
    assert monitor._smart_charge_committed_until("MAIN", now=NOW, sunrise=SUNRISE, config=cfg,
                                                 capacity_wh=30240) is None
    snapshot.pop("full_charge")
    monitor.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": NOW - 60, "mode": "active", "action": "on", "sunrise_ts": SUNRISE},
        executed=True, input_snapshot=snapshot)
    assert monitor._smart_charge_committed_until("MAIN", now=NOW, sunrise=SUNRISE, config=cfg,
                                                 capacity_wh=30240) == NOW + 1800


# ---------- history ----------
def test_history_finds_the_last_full_charge_and_only_reads_new_rows(monitor):
    add_minutes(monitor, NOW - 50 * 86400, 3)                     # full
    add_minutes(monitor, NOW - 10 * 86400, 3, packs=90)           # main alone at 100
    history = monitor._full_charge_history("MAIN", NOW)
    assert history["last_full_ts"] == NOW - 50 * 86400 + 120
    assert history["episodes"] == [(NOW - 50 * 86400, NOW - 50 * 86400 + 120)]
    calls = []
    real = monitor.state.energy.full_charge_evidence
    monitor.state.energy.full_charge_evidence = lambda sn, since, until: calls.append(since) or real(sn, since, until)
    monitor._full_charge_history("MAIN", NOW + 30)                 # cached
    monitor._full_charge_history("MAIN", NOW + 120)
    assert calls == [NOW - monitor.FULL_CHARGE_RESCAN_S]


def _drew(mod, ts, minutes=1):
    """Minutes in which the charger took real power (before the BMS finished)."""
    add_minutes(mod, ts, minutes, main=99, ac_w=900, packs=99)


def _on_ticks(mod, start, end, every=300):
    for ts in range(int(start), int(end), every):
        mod.state.energy.record_smart_charge_decision(
            "MAIN", {"decided_at": ts, "mode": "active", "action": "on"}, executed=True)


def test_bms_finished_on_the_grid_counts_as_full(monitor):
    start = NOW - 3 * 86400
    _on_ticks(monitor, start - 3600, start + 25 * 60)
    _drew(monitor, start - 60)
    add_minutes(monitor, start, 25, main=99, ac_w=20, packs=99)
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] == start + 24 * 60
    # Without the charger switched on the same minutes are not full.
    with monitor.state.energy._conn() as c:
        c.execute("DELETE FROM smart_charge_decisions")
    monitor._FULL_CHARGE_SCAN.clear()
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None


def test_bms_finished_does_not_count_while_the_sun_still_fills_the_battery(monitor):
    # Daytime: the grid input falls to 0 W because the sun covers what the
    # battery takes; the BMS has not finished.
    start = NOW - 3 * 86400
    _on_ticks(monitor, start - 3600, start + 40 * 60)
    _drew(monitor, start - 60)
    add_minutes(monitor, start, 40, main=99, ac_w=0, packs=99, solar_w=600, input_w=600)
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None
    add_minutes(monitor, start, 40, main=99, ac_w=0, packs=99, solar_w=30, input_w=30)
    assert monitor._full_charge_history("MAIN", NOW)["episodes"][0][0] == start + 19 * 60


def test_bms_finished_does_not_count_after_the_plug_stopped_being_commanded_on(monitor):
    # One ON, then no planner rows for 40 minutes (ticks failing, or the
    # laundry interlock switching the plug off): not evidence of charging.
    start = NOW - 3 * 86400
    _on_ticks(monitor, start - 300, start)
    _drew(monitor, start - 60)
    add_minutes(monitor, start, 40, main=99, ac_w=0, packs=99)
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None
    # Ticks every five minutes count again; an OFF decision restarts the
    # twenty minutes, even one the plug did not confirm, and the charger
    # has to take power again after it.
    _on_ticks(monitor, start, start + 600)
    monitor.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": start + 600, "mode": "active", "action": "off"}, executed=False)
    _on_ticks(monitor, start + 900, start + 40 * 60)
    monitor._FULL_CHARGE_SCAN.clear()
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None
    _drew(monitor, start + 900)
    assert monitor._full_charge_history("MAIN", NOW)["episodes"][0][0] == start + (16 + 19) * 60


def test_a_gap_in_pack_data_does_not_make_main_alone_full(monitor):
    # 2026-12-03 again: main at 100 for three hours, the packs at 78-89,
    # and the pack rows stop after a quarter of an hour.
    start = NOW - 3 * 86400
    add_minutes(monitor, start, 15, packs=85)
    add_minutes(monitor, start + 15 * 60, 165, packs=None)
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None


def test_packs_that_went_quiet_hours_before_main_reached_100_still_count(monitor):
    later = NOW - 86400
    add_minutes(monitor, later - 6 * 3600, 240, main=95, packs=85)
    add_minutes(monitor, later, 30, packs=None)
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None


def test_the_twenty_minute_rule_fires_across_minute_by_minute_scans(monitor):
    # Each scan reads only the newest rows; the twenty quiet minutes span
    # many scans, so each re-reads enough of what came before.
    start = NOW - 3600
    _on_ticks(monitor, start - 600, start + 30 * 60)
    _drew(monitor, start - 60)
    monitor._FULL_CHARGE_SCAN["MAIN"] = {"checked_at": 0, "scanned_until": start - 60,
                                         "episodes": [], "last_full_ts": None}
    for minute in range(25):
        add_minutes(monitor, start + minute * 60, 1, main=99, ac_w=10, packs=99, clear=False)
        history = monitor._full_charge_history("MAIN", start + minute * 60 + 61)
    assert history["last_full_ts"] == start + 24 * 60
    assert history["episodes"][0][0] == start + 19 * 60


def test_pack_readings_just_after_the_last_full_minute_count(monitor):
    # Main reads 100 for one minute; the packs' snapshot lands two minutes
    # later at 90%: that minute is not full.
    start = NOW - 86400
    add_minutes(monitor, start, 1, packs=None)
    with monitor.state.energy._conn() as c:
        for p in range(5):
            c.execute("INSERT INTO battery_packs (ts, parent_sn, pack_sn, soc_pct) VALUES (?, 'MAIN', ?, 90)",
                      (start + 120, f"PACK-{p}"))
    monitor._FULL_CHARGE_SCAN.clear()
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None


# ---------- the car ----------
def _no_own_balance(monitor):
    return {**monitor.solar_charge.DEFAULT_CONFIG, "mode": "active", "balance_every_days": 0,
            "balance_spread_trigger_pp": 0}


def test_the_car_is_held_through_the_balance_window_while_due(monitor):
    due, days, _spread, stalled, held = monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90)
    assert due is True and stalled is None and held["due"] is True and days is None
    plan = monitor.solar_charge.compute_plan(
        config=_no_own_balance(monitor), current_soc_pct=90, solar_w=3000, load_w=400,
        ac_input_w=0, telemetry_age_s=5, target_sunrise_soc_pct=25,
        predicted_sunrise_soc_with_diversion=80, predicted_sunrise_soc_baseline=85,
        balance_due=due, full_charge_due=held is not None, full_charge_reason=held["reason"])
    assert plan.action == "off" and plan.reason.startswith("full charge")
    assert "car charging held OFF until the battery reaches 100%" in plan.reason


async def test_the_car_is_held_while_the_grid_run_goes_and_released_when_full(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    held = monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90)[4]
    assert held["state"] == "charging"
    add_minutes(monitor, NOW + 600, 2)
    advance(monitor, monkeypatch, NOW + 900)
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 100)[0] is True
    await monitor._smart_charge_evaluate(device_sn="MAIN")          # the plug goes off
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 100)[0] is False


async def test_a_full_charge_the_bms_finished_at_99_also_closes_the_own_balance_window(monitor, monkeypatch):
    # Main read 100 long ago; the full charge ended with main at 99 (the
    # BMS-finished rule). The 30-day window looks at main alone.
    add_minutes(monitor, NOW - 104 * 86400, 2)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    _on_ticks(monitor, NOW + 300, NOW + 3600)
    _drew(monitor, NOW + 540)
    add_minutes(monitor, NOW + 600, 25, main=99, ac_w=10, packs=99)
    advance(monitor, monkeypatch, NOW + 3600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"] is None
    own = {**monitor.solar_charge.DEFAULT_CONFIG, "mode": "active", "balance_every_days": 30,
           "balance_spread_trigger_pp": 0}
    due, days, *_rest = monitor._balance_due_for("MAIN", own, 99)
    assert due is False and days == pytest.approx((3600 - 600 - 24 * 60) / 86400, abs=0.001)


def test_the_car_is_not_held_when_the_setting_is_off(monitor):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90) == (False, None, 0.0, None, None)


async def test_excess_solar_status_line_names_the_full_charge(monitor):
    status = monitor.api_solar_charge_status("MAIN")
    assert status["full_charge"]["due"] is True and status["full_charge"]["state"] == "scheduled"


# ---------- settings ----------
async def _post(monitor, body):
    from fastapi import Request
    receive = AsyncMock(return_value={"type": "http.request", "body": json.dumps(body).encode()})
    return await monitor.api_smart_charge_set(
        Request({"type": "http", "method": "POST", "headers": []}, receive), device_sn="MAIN")


def test_defaults_are_off_and_every_three_months(isolated_data):
    import smart_charge
    smart_charge = importlib.reload(smart_charge)
    cfg = smart_charge.get_config("NEW")
    assert cfg["full_charge_enabled"] is False and cfg["full_charge_every_months"] == 3
    assert smart_charge._validate_config({"mode": "active"})["full_charge_every_months"] == 3


@pytest.mark.parametrize(("value", "kept"), [(1, 1), (12, 12), (6.0, 6), (0, 3), (13, 3), (2.5, 3),
                                             ("3", 3), (True, 3), (None, 3)])
def test_interval_is_a_whole_number_of_months_from_1_to_12(isolated_data, value, kept):
    import smart_charge
    assert smart_charge._validate_config({"full_charge_every_months": value})["full_charge_every_months"] == kept


@pytest.mark.parametrize("body", [{"full_charge_every_months": 0}, {"full_charge_every_months": 13},
                                  {"full_charge_every_months": 2.5}, {"full_charge_every_months": "3"},
                                  {"full_charge_every_months": True}, {"full_charge_enabled": "yes"}])
async def test_invalid_full_charge_settings_are_rejected(monitor, body):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        await _post(monitor, body)
    assert error.value.status_code == 400


async def test_settings_round_trip_and_survive_a_save_without_them(monitor):
    saved = await _post(monitor, {**monitor.smart_charge.get_config("MAIN"),
                                  "full_charge_enabled": True, "full_charge_every_months": 6})
    assert saved["config"]["full_charge_every_months"] == 6 and saved["full_charge"]["every_months"] == 6
    # The classic page saves only its own fields.
    saved = await _post(monitor, {"mode": "active", "kasa_device_host": "test-plug", "target_sunrise_soc_pct": 30})
    assert saved["config"]["full_charge_enabled"] is True
    assert saved["config"]["full_charge_every_months"] == 6
    got = monitor.api_smart_charge_get("MAIN")
    assert got["full_charge"]["enabled"] is True and got["config"]["full_charge_every_months"] == 6


# ---------- pages and alerts ----------
async def test_overview_shows_the_full_charge_and_its_headline(monitor):
    add_minutes(monitor, NOW - 200 * 86400, 2)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    page = monitor.api_v2_overview("MAIN")
    full = page["plan"]["full_charge"]
    assert set(full) >= {"enabled", "every_months", "last_full_ts", "due_ts", "due", "state", "starts_ts",
                         "estimate_h"}
    assert full["state"] == "charging" and full["last_full_ts"] == NOW - 200 * 86400 + 60
    assert page["headline"]["title"] == "Charging to 100% to balance the packs."
    assert page["plan"]["charging_now"] is True


async def test_activity_lists_each_full_charge_once(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 30)
    advance(monitor, monkeypatch, NOW + 3 * 3600)
    page = monitor.api_v2_overview("MAIN")
    full = [event for event in page["activity"] if event["kind"] == "battery_full"]
    assert [event["ts"] for event in full] == [NOW + 3600]
    assert full[0]["title"] == "Battery full (100%)"


async def test_full_charge_done_alert_once_per_full_charge(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    advance(monitor, monkeypatch, NOW + 2 * 3600)
    facts = monitor._alert_facts(monitor.api_app_summary())
    assert facts["full_charge"]["done_ts"] == NOW + 3600
    config = monitor.alerts.default_config()
    found = monitor.alerts.conditions(facts, config)
    assert found["full_charge_done"].priority == "low" and found["full_charge_done"].key == str(NOW + 3600)
    advance(monitor, monkeypatch, NOW + 14 * 3600)
    assert monitor._alert_facts(monitor.api_app_summary())["full_charge"]["done_ts"] is None


# ---------- no pause under an hour before a new run ----------
def _command(mod, ts, action):
    mod.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": ts, "mode": "active", "action": action, "sunrise_ts": SUNRISE}, executed=True)


def test_idle_ticks_do_not_hold_back_a_new_run(monitor):
    # Every idle tick sends OFF again: none of them is the end of a charge.
    for minutes in range(5, 300, 5):
        _command(monitor, NOW - minutes * 60, "off")
    assert monitor._full_charge_pause_until("MAIN", NOW, monitor.smart_charge.get_config("MAIN")) is None


def test_a_new_run_starts_an_hour_after_the_last_charge_ended(monitor):
    _command(monitor, NOW - 3000, "on")
    _command(monitor, NOW - 1200, "off")             # the charge ended 20 minutes ago
    _command(monitor, NOW - 600, "off")              # an idle tick since
    cfg = monitor.smart_charge.get_config("MAIN")
    assert monitor._full_charge_pause_until("MAIN", NOW, cfg) == NOW - 1200 + 3600
    assert monitor._full_charge_pause_until("MAIN", NOW + 2400, cfg) is None


async def test_the_planned_start_holds_through_idle_ticks(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 1},
                                    device_sn="MAIN")
    for hour in monitor.forecast["forecast"]:
        hour["predicted_soc"] = 99.0             # the battery holds while it waits
    add_minutes(monitor, NOW - 40 * 86400, 2)
    monitor.state.last_status["battery_percent"] = 99
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 99} for i in range(5)]
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    start = plan.full_charge["starts_ts"]
    for ts in range(NOW + 300, int(start), 300):
        advance(monitor, monkeypatch, ts)
        plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
        assert plan.action == "off" and plan.full_charge["starts_ts"] == pytest.approx(start, abs=60)
    advance(monitor, monkeypatch, start + 1)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and plan.full_charge["state"] == "charging"


# ---------- the status path alone (no planner tick) ----------
async def test_the_status_shows_a_finished_run_but_leaves_the_plug_to_the_planner_tick(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 2)
    advance(monitor, monkeypatch, NOW + 3600 + 300)
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "idle" and status["completed_ts"] == NOW + 3600
    assert status["stopping"] is True
    entry = state_file(monitor)
    assert entry["run"] is not None and entry["ended_ts"] is None


async def test_switching_grid_charging_off_mid_run_ends_it_and_frees_the_car_to_the_sun(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "off"}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 600)
    assert await monitor._smart_charge_evaluate(device_sn="MAIN") is None      # no planner tick at all
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "waiting_for_sun" and state_file(monitor)["run"] is None


async def test_without_a_grid_run_the_car_is_held_for_a_week_then_released(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "off"}, device_sn="MAIN")
    held = monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90)
    assert held[0] is True and held[4]["state"] == "waiting_for_sun"
    advance(monitor, monkeypatch, NOW + 7 * 86400 - 60)
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 7 * 86400)
    assert monitor._full_charge_car_hold("MAIN") is None
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90)[0] is False
    page = monitor.api_smart_charge_get("MAIN")["full_charge"]
    assert page["car_released"] is True and page["due"] is True
    assert page["reason"] == "full charge due: grid charging is off, so the car is charging again"
    # The next due date (three months after the period began) holds it again.
    advance(monitor, monkeypatch, NOW + 92 * 86400)
    assert monitor._full_charge_car_hold("MAIN") is not None


async def test_test_mode_never_holds_the_car(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "test"},
                                    device_sn="MAIN")
    for ts in (NOW, NOW + 3600, NOW + 8 * 86400):
        advance(monitor, monkeypatch, ts)
        await monitor._smart_charge_evaluate(device_sn="MAIN")
        assert monitor._full_charge_car_hold("MAIN") is None, ts
        assert monitor._full_charge_status("MAIN")["dry_run"] is True
    # Grid charging off (not test mode) holds it for a week of the period (decision 2).
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "off"}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 3600)
    assert monitor._full_charge_car_hold("MAIN") is not None


async def test_reaching_full_wakes_the_planner_from_the_event_loop(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor._full_charge_history("MAIN", NOW + 100)
    monitor.state.smart_charge_wake.clear()
    add_minutes(monitor, NOW + 3600, 2)
    monitor._FULL_CHARGE_SCAN["MAIN"] = {**monitor._FULL_CHARGE_SCAN.get("MAIN", {}), "checked_at": NOW,
                                         "scanned_until": NOW + 3000, "episodes": [], "last_full_ts": None}
    monitor._full_charge_history("MAIN", NOW + 3600 + 120)
    assert monitor.state.smart_charge_wake.is_set()


def test_a_page_in_a_worker_thread_wakes_the_planner_through_the_event_loop(monitor):
    from unittest.mock import MagicMock

    monitor.full_charge.update_state("MAIN", {"run": {"started_ts": NOW, "estimate_h": 5}})
    add_minutes(monitor, NOW + 60, 2)
    monitor._FULL_CHARGE_SCAN["MAIN"] = {"checked_at": NOW - 600, "scanned_until": NOW - 600,
                                         "episodes": [], "last_full_ts": None}
    monitor.state.loop = MagicMock()
    monitor.state.loop.is_closed.return_value = False
    monitor._full_charge_history("MAIN", NOW + 200)          # no running loop in this thread
    assert not monitor.state.smart_charge_wake.is_set()       # not touched from this thread
    monitor.state.loop.call_soon_threadsafe.assert_called_once_with(monitor.state.smart_charge_wake.set)


async def test_a_long_hold_does_not_use_up_the_safety_bound(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    limit = monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"])
    context = {"blocked_now": True, "timing_uncertain": True, "charge_not_before_ts": None,
               "expected_finish_ts": None}
    monkeypatch.setattr(monitor.lg_thinq, "planning_context", lambda cfg, now_ts: dict(context))
    monkeypatch.setattr(monitor.lg_thinq, "block_reason", lambda cfg: "LG 240 V interlock: manual hold")
    advance(monitor, monkeypatch, NOW + 3600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 3600 + limit)               # a hold longer than the bound
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "charging"
    monkeypatch.setattr(monitor.lg_thinq, "planning_context", lambda cfg, now_ts: None)
    monkeypatch.setattr(monitor.lg_thinq, "block_reason", lambda cfg: None)
    advance(monitor, monkeypatch, NOW + 3600 + limit + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and state_file(monitor)["failed_ts"] is None
    run = state_file(monitor)["run"]
    assert run["started_ts"] == NOW and run["held_s"] == pytest.approx(limit + 300)
    # The bound still comes once the charging time itself runs out.
    advance(monitor, monkeypatch, NOW + 2 * limit + 3600 + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "could_not_finish" and state_file(monitor)["failed_ts"] is not None


async def test_switching_the_setting_off_mid_run_leaves_the_duration_budget_alone(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    entry = state_file(monitor)
    assert entry["run"] is None and entry["ended_ts"] is None


async def test_with_the_setting_off_no_tick_reads_full_charge_history(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")

    reads = []
    monkeypatch.setattr(monitor.state.energy, "full_charge_evidence",
                        lambda *args: reads.append(args) or {"minutes": [], "packs": [], "grid_on": []})
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "idle"
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"}) is None
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90)[0] is False
    assert reads == []


async def test_the_first_history_scan_runs_off_the_event_loop(monitor):
    import threading

    threads = []
    real = monitor.state.energy.full_charge_evidence
    monitor.state.energy.full_charge_evidence = (
        lambda sn, since, until: threads.append(threading.current_thread()) or real(sn, since, until))
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert threads and threads[0] is not threading.main_thread()


async def test_a_dry_run_does_not_replace_the_plan_the_pages_show(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    kept = dict(monitor._FULL_CHARGE_PLANNED["MAIN"])
    advance(monitor, monkeypatch, NOW + 60)
    await monitor._smart_charge_evaluate(record=False, device_sn="MAIN")
    assert monitor._FULL_CHARGE_PLANNED["MAIN"] == kept


async def test_an_old_plan_is_not_shown_as_current(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 1},
                                    device_sn="MAIN")
    add_minutes(monitor, NOW - 40 * 86400, 2)
    monitor.state.last_status["battery_percent"] = 99
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 99} for i in range(5)]
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "scheduled"
    advance(monitor, monkeypatch, NOW + 600)
    assert monitor._full_charge_status("MAIN")["starts_ts"] == plan.full_charge["starts_ts"]
    advance(monitor, monkeypatch, NOW + 3600)                 # no tick since (weather down)
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "scheduled" and status["starts_ts"] is None


async def test_the_scheduled_start_counts_the_drain_while_it_waits(monitor):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 1},
                                    device_sn="MAIN")
    add_minutes(monitor, NOW - 40 * 86400, 2)
    monitor.state.last_status["battery_percent"] = 97
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 97} for i in range(5)]
    flat = await monitor._smart_charge_evaluate(record=False, device_sn="MAIN")
    for h, hour in enumerate(monitor.forecast["forecast"]):
        hour["predicted_soc"] = 89 - (h + 1) * 2.0           # 2 %/h drain while it waits
    drained = await monitor._smart_charge_evaluate(record=False, device_sn="MAIN")
    assert drained.full_charge["state"] == "scheduled"
    assert drained.full_charge["starts_ts"] < flat.full_charge["starts_ts"] - 1800
    assert drained.full_charge["estimate_h"] > flat.full_charge["estimate_h"]


async def test_a_forecast_that_only_touches_100_is_not_trusted_with_the_top(monitor):
    # 100% for one hour, then the home outruns the sun: the BMS's slow last
    # percent needs more, so the grid does it.
    monitor.forecast["forecast"][12]["predicted_soc"] = 100.0
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "charging" and plan.full_charge["sun_ts"] is None


async def test_after_a_missed_sun_day_the_grid_does_it(monitor, monkeypatch):
    for hour in monitor.forecast["forecast"][12:16]:
        hour["predicted_soc"] = 100.0
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "waiting_for_sun"
    sun = plan.full_charge["sun_ts"]
    assert state_file(monitor)["sun_wait_ts"] == sun
    # The day passes without a full charge; the forecast still promises sun.
    later = sun + 3 * 3600 + 60
    advance(monitor, monkeypatch, later)
    monitor.forecast["forecast"] = [{**hour, "ts": hour["ts"] - NOW + later} for hour in monitor.forecast["forecast"]]
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] in ("scheduled", "charging") and plan.full_charge["sun_ts"] is None


async def test_the_due_date_keeps_the_local_clock_across_daylight_saving(monitor, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("America/Los_Angeles")
    monkeypatch.setattr(monitor.device_location, "get_timezone_name", lambda: "America/Los_Angeles")
    last = datetime(2026, 10, 16, 15, 29, tzinfo=zone).timestamp()
    add_minutes(monitor, last, 1)
    advance(monitor, monkeypatch, datetime(2026, 12, 4, 12, 0, tzinfo=zone).timestamp())
    status = monitor._full_charge_status("MAIN")
    assert status["due_ts"] == datetime(2027, 1, 16, 15, 29, tzinfo=zone).timestamp()


async def test_the_measured_top_off_allowance_sets_the_estimate(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(record=False, device_sn="MAIN")
    monkeypatch.setattr(monitor, "_full_charge_top_off", lambda *args: 6.0)
    longer = await monitor._smart_charge_evaluate(record=False, device_sn="MAIN")
    assert longer.full_charge["estimate_h"] == pytest.approx(plan.full_charge["estimate_h"] + 3.0, abs=0.01)


async def test_a_scheduled_full_charge_trims_planner_charging_that_runs_into_it(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 1},
                                    device_sn="MAIN")
    add_minutes(monitor, NOW - 40 * 86400, 2)
    monitor.state.last_status["battery_percent"] = 99
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 99} for i in range(5)]
    real = monitor.smart_charge.compute_plan

    def planner(**kwargs):
        plan = real(**kwargs)
        plan.planned_intervals = [{"start": NOW + 1800, "end": SUNRISE}]
        return plan

    monkeypatch.setattr(monitor.smart_charge, "compute_plan", planner)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    start = int(plan.full_charge["starts_ts"])
    assert plan.planned_intervals == [{"start": NOW + 1800, "end": start},
                                      {"start": start, "end": pytest.approx(SUNRISE, abs=2)}]


# ---------- a run that gives up, holds, quiet packs (simulation and review, round 2) ----------
def _hold(monitor, monkeypatch, on):
    context = {"blocked_now": True, "timing_uncertain": False, "charge_not_before_ts": None,
               "expected_finish_ts": None}
    monkeypatch.setattr(monitor.lg_thinq, "planning_context", lambda cfg, now_ts: dict(context) if on else None)
    monkeypatch.setattr(monitor.lg_thinq, "block_reason", lambda cfg: "LG 240 V interlock: manual hold" if on else None)


async def test_a_run_that_gives_up_while_the_planner_wants_to_charge_keeps_the_plug_on(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    limit = monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"])
    monitor.planner_action = "on"          # the planner wants to charge when the bound comes
    stop = NOW + limit + 1
    advance(monitor, monkeypatch, stop)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and "; full charge stopped: could not reach 100%" in plan.reason
    assert plan.reason.endswith("; grid charging carries on as planned")
    assert plan.full_charge["state"] == "could_not_finish"
    assert {call.args for call in monitor.toggle.await_args_list} == {("test-plug", True)}   # never off
    entry = state_file(monitor)
    assert entry["failed_ts"] == stop and entry["ended_ts"] == stop and entry["run"]["handed_over_ts"] == stop
    assert monitor._full_charge_car_hold("MAIN") is not None          # the grid plug is still on
    advance(monitor, monkeypatch, stop + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and state_file(monitor)["run"] is not None
    # The planner's own OFF ends it; the car is free once that is confirmed.
    monitor.planner_action = "off"
    advance(monitor, monkeypatch, stop + 2400)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and state_file(monitor)["run"] is None
    assert state_file(monitor)["failed_ts"] == stop and state_file(monitor)["ended_ts"] == stop
    assert monitor._full_charge_car_hold("MAIN") is None
    assert monitor._full_charge_events("MAIN", stop + 2500)[-1]["kind"] == "full_charge_failed"


def _clocked_planner(monitor, monkeypatch):
    """Decisions recorded at the time they are made (the fixture's planner
    stamps every plan NOW): the hour's pause reads the executed commands."""
    inner = monitor.smart_charge.compute_plan

    def planner(**kwargs):
        plan = inner(**kwargs)
        plan.decided_at = int(monitor.time.time())
        return plan

    monkeypatch.setattr(monitor.smart_charge, "compute_plan", planner)


async def test_after_a_full_charge_switches_the_plug_off_the_planner_waits_an_hour(monitor, monkeypatch):
    _clocked_planner(monitor, monkeypatch)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    limit = monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"])
    stop = NOW + limit + 1
    _on_ticks(monitor, stop - 3600, stop)                 # the run's ON, repeated every tick
    advance(monitor, monkeypatch, stop)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and state_file(monitor)["run"] is None
    # Five minutes later the planner would like to charge: not before an hour is up.
    monitor.planner_action = "on"
    advance(monitor, monkeypatch, stop + 300)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.planner_calls[-1]["charge_not_before_ts"] == int(stop) + 3600
    advance(monitor, monkeypatch, stop + 3600 + 1)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.planner_calls[-1]["charge_not_before_ts"] is None


async def test_the_planner_also_waits_an_hour_after_the_plug_went_off_at_full(monitor, monkeypatch):
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    await monitor._smart_charge_evaluate(device_sn="MAIN")            # full: the plug goes off
    advance(monitor, monkeypatch, NOW + 3600 + 540)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.planner_calls[-1]["charge_not_before_ts"] == NOW + 3600 + 240 + 3600


async def test_with_the_setting_off_the_planner_gets_no_extra_wait(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    _command(monitor, NOW - 3000, "on")
    _command(monitor, NOW - 600, "off")
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.planner_calls[-1]["charge_not_before_ts"] is None


async def test_a_run_that_gave_up_holds_the_car_until_its_off_is_confirmed(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    limit = monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"])
    stop = NOW + limit + 1
    monitor.toggle.return_value = {"is_on": True}            # the plug does not confirm OFF
    advance(monitor, monkeypatch, stop)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "could_not_finish"
    entry = state_file(monitor)
    assert entry["run"]["failed_ts"] == stop and entry["failed_ts"] is None
    assert monitor._full_charge_car_hold("MAIN") is not None
    status = monitor._full_charge_status("MAIN")
    assert status["stopping"] is True and status["state"] == "could_not_finish"
    advance(monitor, monkeypatch, stop + 300)                 # the OFF is sent again
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and monitor.toggle.await_args_list[-1].args == ("test-plug", False)
    assert state_file(monitor)["run"] is not None
    monitor.toggle.return_value = {"is_on": False}
    advance(monitor, monkeypatch, stop + 600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    entry = state_file(monitor)
    assert entry["run"] is None and entry["failed_ts"] == stop and entry["ended_ts"] == stop + 600
    assert entry["failed_reason"].startswith("full charge stopped: could not reach 100%")
    assert monitor._full_charge_car_hold("MAIN") is None


async def test_a_two_day_manual_hold_does_not_turn_into_could_not_reach_100(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    limit = monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"])
    _hold(monitor, monkeypatch, True)
    advance(monitor, monkeypatch, NOW + 3600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 49 * 3600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    # The home drained the battery during the hold.
    monitor.state.last_status["battery_percent"] = 5
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 5} for i in range(5)]
    _hold(monitor, monkeypatch, False)
    advance(monitor, monkeypatch, NOW + 49 * 3600 + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on"
    run = state_file(monitor)["run"]
    assert run["bound_s"] > limit + 3600 and run["need_after_hold_h"] > plan.full_charge["estimate_h"]
    # Past the bound the start's estimate gave, it is still one run.
    advance(monitor, monkeypatch, NOW + 49 * 3600 + 300 + limit)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and plan.full_charge["state"] == "charging"
    assert state_file(monitor)["failed_ts"] is None


async def test_a_run_whose_packs_went_quiet_stops_when_the_battery_stops_taking_charge(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW, 30, main=99, ac_w=900, packs=90)            # packs report, then stop
    add_minutes(monitor, NOW + 1800, 120, main=99, ac_w=900, packs=None)
    add_minutes(monitor, NOW + 9000, 30, main=100, ac_w=0, packs=None)    # the charger stops taking power
    advance(monitor, monkeypatch, NOW + 9000 + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on"                                            # quiet for 10 minutes only
    advance(monitor, monkeypatch, NOW + 9000 + 1500)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.reason.startswith(
        "full charge stopped: the battery stopped taking charge, but the packs have not reported since")
    entry = state_file(monitor)
    assert entry["run"] is None and entry["failed_ts"] == NOW + 9000 + 1500
    assert "100% could not be confirmed" in entry["failed_reason"]
    assert monitor._full_charge_car_hold("MAIN") is None
    assert monitor._full_charge_history("MAIN", NOW + 9000 + 1500)["last_full_ts"] is None


async def test_with_the_packs_reporting_an_idle_charger_does_not_end_the_run(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW, 150, main=99, ac_w=900, packs=90)
    add_minutes(monitor, NOW + 9000, 30, main=99, ac_w=0, packs=95)
    advance(monitor, monkeypatch, NOW + 9000 + 1500)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and state_file(monitor)["run"] is not None


async def test_a_manual_hold_left_on_frees_the_car_after_a_week_of_the_due_period(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "lg_interlock_enabled": True,
                                     "lg_manual_hold": True}, device_sn="MAIN")
    _hold(monitor, monkeypatch, True)
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["paused"] is True
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "charging" and status["paused"] is True
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 7 * 86400 + 60)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["car_released"] is True and monitor._full_charge_car_hold("MAIN") is None
    assert monitor._full_charge_status("MAIN")["reason"] == (
        "full charge due: grid charging is on hold, so the car is charging again")
    # The hold ends: the run carries on and the car waits again.
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "lg_manual_hold": False},
                                    device_sn="MAIN")
    _hold(monitor, monkeypatch, False)
    advance(monitor, monkeypatch, NOW + 7 * 86400 + 360)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and monitor._full_charge_car_hold("MAIN") is not None


def test_a_page_with_an_older_read_does_not_undo_the_planners_sun_day(monitor):
    stale = monitor.full_charge.load_state("MAIN")                # read before the due period began
    monitor.full_charge.update_state("MAIN", {"due_since": NOW - 60, "sun_wait_ts": NOW + 3600})
    monitor._full_charge_settle("MAIN", monitor.smart_charge.get_config("MAIN"),
                                monitor._full_charge_history("MAIN", NOW), stale, NOW,
                                tz=monitor._full_charge_tz(NOW), persist=True)
    entry = state_file(monitor)
    assert entry["sun_wait_ts"] == NOW + 3600 and entry["due_since"] == NOW - 60


async def test_the_sun_day_is_forgotten_when_a_due_period_starts_and_when_it_ends(monitor, monkeypatch):
    monitor.full_charge.update_state("MAIN", {"sun_wait_ts": NOW - 86400})       # from an earlier period
    monitor._full_charge_status("MAIN")
    entry = state_file(monitor)
    assert entry["due_since"] == NOW and entry["sun_wait_ts"] is None
    monitor.full_charge.update_state("MAIN", {"sun_wait_ts": NOW + 3600})
    add_minutes(monitor, NOW + 600, 2)
    advance(monitor, monkeypatch, NOW + 900)
    monitor._full_charge_status("MAIN")
    entry = state_file(monitor)
    assert entry["due_since"] is None and entry["sun_wait_ts"] is None and entry["completed_ts"] == NOW + 600


async def test_the_first_sun_day_waited_for_is_kept_while_the_forecast_moves(monitor, monkeypatch):
    for hour in monitor.forecast["forecast"][12:16]:
        hour["predicted_soc"] = 100.0
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    sun = plan.full_charge["sun_ts"]
    for hour in monitor.forecast["forecast"][12:16]:
        hour["predicted_soc"] = 89.0
    for hour in monitor.forecast["forecast"][20:24]:
        hour["predicted_soc"] = 100.0                   # the sun moves to the next day
    advance(monitor, monkeypatch, NOW + 3600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "waiting_for_sun" and plan.full_charge["sun_ts"] > sun
    assert state_file(monitor)["sun_wait_ts"] == sun


def test_a_give_up_only_ends_the_run_it_was_decided_for(monitor):
    old = {"started_ts": NOW - 40 * 3600, "estimate_h": 10.0}
    monitor.full_charge.update_state("MAIN", {"run": {"started_ts": NOW, "estimate_h": 5.0}})
    ended = {**old, "failed_ts": NOW, "failed_reason": "full charge stopped"}
    decision = {"event": "failed", "run": ended, "reason": "full charge stopped", "stopping": True}
    monitor._full_charge_record("MAIN", decision, old, NOW)
    assert state_file(monitor)["run"] == {"started_ts": NOW, "estimate_h": 5.0}
    monitor._full_charge_after_command("MAIN", decision, action="off", executed=True, now=NOW)
    entry = state_file(monitor)
    assert entry["run"] == {"started_ts": NOW, "estimate_h": 5.0} and entry["failed_ts"] is None
    handed = {"event": "handed_over", "run": {**ended, "handed_over_ts": NOW}, "reason": "x", "stopping": True}
    monitor._full_charge_record("MAIN", handed, old, NOW)
    entry = state_file(monitor)
    assert entry["run"]["started_ts"] == NOW and entry["failed_ts"] is None and entry["ended_ts"] is None


async def test_changing_the_interval_mid_run_leaves_the_duration_budget_alone(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 1},
                                    device_sn="MAIN")
    add_minutes(monitor, NOW - 50 * 86400, 2)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "charging"
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 3},
                                    device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    entry = state_file(monitor)
    assert plan.full_charge["state"] == "idle" and entry["run"] is None and entry["ended_ts"] is None


async def test_a_charger_slow_to_start_is_not_a_finished_bms(monitor):
    # The plug is commanded on, main and packs sit at 99%, the charger takes
    # nothing for 25 minutes (slow start, seen live): not full.
    start = NOW - 3 * 86400
    _on_ticks(monitor, start - 300, start + 30 * 60)
    add_minutes(monitor, start, 25, main=99, ac_w=0, packs=99)
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] is None


# ---------- off the event loop ----------
async def test_saving_the_settings_reads_full_charge_history_off_the_event_loop(monitor):
    import threading

    threads = []
    real = monitor.state.energy.full_charge_evidence
    monitor.state.energy.full_charge_evidence = (
        lambda sn, since, until: threads.append(threading.current_thread()) or real(sn, since, until))
    monitor._FULL_CHARGE_SCAN.clear()
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "full_charge_every_months": 6})
    assert threads and threading.main_thread() not in threads


async def test_the_alerts_tick_reads_full_charge_history_off_the_event_loop(monitor):
    import threading

    threads = []
    real = monitor.state.energy.full_charge_evidence
    monitor.state.energy.full_charge_evidence = (
        lambda sn, since, until: threads.append(threading.current_thread()) or real(sn, since, until))
    monitor.alerts.set_config({"enabled": True})
    monitor._FULL_CHARGE_SCAN.clear()
    await monitor._alerts_tick(now=NOW)
    assert threads and threading.main_thread() not in threads


def test_two_cold_history_scans_at_once_read_the_history_once(monitor):
    import threading
    import time as real_time

    reads, gate = [], threading.Event()
    real = monitor.state.energy.full_charge_evidence

    def slow(sn, since, until):
        reads.append(since)
        gate.wait(2.0)
        return real(sn, since, until)

    monitor.state.energy.full_charge_evidence = slow
    monitor._FULL_CHARGE_SCAN.clear()
    workers = [threading.Thread(target=monitor._full_charge_history, args=("MAIN", NOW)) for _ in range(2)]
    for worker in workers:
        worker.start()
    real_time.sleep(0.3)
    gate.set()
    for worker in workers:
        worker.join(5)
    assert len(reads) == 1


# ---------- the setting off, decision 4 ----------
async def test_with_the_setting_off_the_pages_show_nothing_of_it_but_the_form_line(monitor, monkeypatch):
    add_minutes(monitor, NOW - 3 * 3600, 2)                     # a full charge this afternoon
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    page = monitor.api_v2_overview("MAIN")
    assert page["plan"]["full_charge"] is None
    assert not [event for event in page["activity"] if event["kind"] in ("battery_full", "full_charge_failed")]
    assert monitor.api_solar_charge_status("MAIN")["full_charge"] is None
    form = monitor.api_smart_charge_get("MAIN")["full_charge"]
    assert form["enabled"] is False and form["last_full_ts"] == NOW - 3 * 3600 + 60
    # The same afternoon with the setting on: listed.
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": True},
                                    device_sn="MAIN")
    page = monitor.api_v2_overview("MAIN")
    assert [event["ts"] for event in page["activity"] if event["kind"] == "battery_full"] == [NOW - 3 * 3600]


async def test_the_overview_passes_on_every_field_the_pages_read(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "off"}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 8 * 86400)
    monitor._full_charge_status("MAIN", NOW)                 # the due period began a week ago
    full = monitor.api_v2_overview("MAIN")["plan"]["full_charge"]
    assert full["car_released"] is True
    assert {"stopping", "paused", "dry_run"} <= set(full)


def _own_rule(monitor):
    return {**monitor.solar_charge.DEFAULT_CONFIG, "mode": "active", "balance_every_days": 30,
            "balance_spread_trigger_pp": 25, "balance_max_window_days": 7, "balance_target_main_pct": 100}


def test_with_the_setting_on_and_not_due_neither_old_trigger_holds_the_car(monitor):
    # Decision 4: main last at 100% 49 days ago (calendar trigger 30 days)
    # and the packs 30 points apart (spread trigger 25): the full charge
    # (every 3 months, not due) replaces both.
    add_minutes(monitor, NOW - 49 * 86400, 2)
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 60 + 10 * (i % 4)}
                                                 for i in range(5)]
    due, days, spread, stalled, held = monitor._balance_due_for("MAIN", _own_rule(monitor), 99)
    assert (due, stalled, held) == (False, None, None)
    assert spread == 30 and days == pytest.approx(49 - 60 / 86400, abs=0.001)
    assert monitor._BALANCE_WINDOW_OPEN.get("MAIN") is None
    plan = monitor.solar_charge.compute_plan(
        config=_own_rule(monitor), current_soc_pct=90, solar_w=3000, load_w=400, ac_input_w=0,
        telemetry_age_s=5, target_sunrise_soc_pct=25, predicted_sunrise_soc_with_diversion=80,
        predicted_sunrise_soc_baseline=85, balance_due=due, days_since_full=days, pack_spread_pp=spread)
    assert plan.action == "on"


def test_with_the_setting_off_the_old_balance_rule_is_as_before(monitor):
    add_minutes(monitor, NOW - 49 * 86400, 2)
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    calendar_only = {**_own_rule(monitor), "balance_spread_trigger_pp": 0}
    due, days, _spread, stalled, held = monitor._balance_due_for("MAIN", calendar_only, 99)
    assert due is True and stalled is None and held is None and days == pytest.approx(49, abs=0.01)
    monitor._balance_window_closed("MAIN")
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 60 + 10 * (i % 4)}
                                                 for i in range(5)]
    spread_only = {**_own_rule(monitor), "balance_every_days": 0}
    assert monitor._balance_due_for("MAIN", spread_only, 99)[0] is True


def test_the_car_reason_while_grid_charging_switches_off_after_a_full_charge(monitor):
    plan = monitor.solar_charge.compute_plan(
        config=_no_own_balance(monitor), current_soc_pct=100, solar_w=3000, load_w=400, ac_input_w=0,
        telemetry_age_s=5, target_sunrise_soc_pct=25, predicted_sunrise_soc_with_diversion=80,
        predicted_sunrise_soc_baseline=85, balance_due=True, full_charge_due=True,
        full_charge_reason="full charge done: the battery reached 100%; grid charging is switching off",
        full_charge_stopping=True)
    assert plan.reason == ("full charge done: the battery reached 100%; grid charging is switching off — "
                           "car charging held OFF until grid charging is confirmed off")


async def test_the_excess_solar_tick_reads_full_charge_history_off_the_event_loop(monitor, monkeypatch,
                                                                                    isolated_data):
    import threading

    monkeypatch.setattr(monitor.solar_charge, "CONFIG_PATH", str(isolated_data / "solar_charge.json"))
    monkeypatch.setattr(monitor.solar_charge, "OVERLOAD_STATE_PATH", str(isolated_data / "overload.json"))
    monitor.solar_charge.set_config({**monitor.solar_charge.DEFAULT_CONFIG, "mode": "active",
                                     "kasa_device_host": "car-plug"}, device_sn="MAIN")
    monkeypatch.setattr(monitor.kasa_client, "status", AsyncMock(return_value={"is_on": False, "power_w": 0.0}))
    monitor.state.last_status.update({"ac_input_w": 0, "solar_input_w": 0, "output_power_w": 400,
                                      "input_power_w": 0})
    monitor.state.last_update_ts = NOW - 1
    threads = []
    real = monitor.state.energy.full_charge_evidence
    monitor.state.energy.full_charge_evidence = (
        lambda sn, since, until: threads.append(threading.current_thread()) or real(sn, since, until))
    monitor._FULL_CHARGE_SCAN.clear()
    plan = await monitor._solar_charge_evaluate(record=False, device_sn="MAIN")
    assert plan is not None and "full charge due" in plan.reason
    assert threads and threading.main_thread() not in threads


async def test_a_plug_that_does_not_confirm_off_for_half_an_hour_is_reported(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    monitor.toggle.return_value = {"is_on": True}             # the OFF is never confirmed
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None
    # Half an hour after the first OFF the plug did not confirm.
    advance(monitor, monkeypatch, NOW + 3600 + 240 + 1799)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None
    advance(monitor, monkeypatch, NOW + 3600 + 240 + 1800)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] == NOW + 3600 + 240
    assert monitor._full_charge_car_hold("MAIN") is not None          # still protective


async def test_a_give_up_waiting_for_its_off_is_kept_when_grid_charging_is_switched_off(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    limit = monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"])
    monitor.toggle.return_value = {"is_on": True}            # the OFF is not confirmed
    advance(monitor, monkeypatch, NOW + limit + 1)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"]["failed_ts"] == NOW + limit + 1
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "off"}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + limit + 60)
    status = monitor._full_charge_status("MAIN")
    entry = state_file(monitor)
    assert entry["run"] is None and entry["failed_ts"] == NOW + limit + 1
    assert entry["failed_reason"].startswith("full charge stopped: could not reach 100%")
    assert status["state"] == "could_not_finish" and status["due"] is False


# ---------- round 4 ----------
async def test_a_handed_over_run_whose_off_the_plug_never_confirms_is_reported(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    stop = NOW + monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"]) + 1
    monitor.planner_action = "on"                              # handed over: the planner keeps charging
    advance(monitor, monkeypatch, stop)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.full_charge.handed_over(state_file(monitor)["run"])
    advance(monitor, monkeypatch, stop + 3600)                 # the planner's charge is no fault
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None
    monitor.planner_action = "off"
    monitor.toggle.return_value = {"is_on": True}              # the planner's OFF is never confirmed
    for minutes in range(5, 40, 5):
        advance(monitor, monkeypatch, stop + 3600 + minutes * 60)
        await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"]["off_pending_since"] == stop + 3600 + 300
    assert monitor._full_charge_car_hold("MAIN") is not None
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] == stop + 3600 + 300
    monitor.toggle.return_value = {"is_on": False}
    advance(monitor, monkeypatch, stop + 3600 + 45 * 60)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"] is None and monitor._full_charge_car_hold("MAIN") is None
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None


def test_a_slow_top_off_is_found_by_minute_by_minute_scans_as_by_one_cold_scan(monitor):
    # Grid on throughout: an hour at 900 W, then 150 minutes at 120 W (more
    # than the 2-hour rescan), then 25 quiet minutes at 20 W with all at 99%.
    start = NOW - 2 * 86400
    _on_ticks(monitor, start - 300, start + 300 * 60)
    add_minutes(monitor, start, 60, main=99, ac_w=900, packs=98, clear=False)
    monitor._FULL_CHARGE_SCAN.clear()
    monitor._full_charge_history("MAIN", start + 3600)
    for minute in range(60, 235):
        ts = start + minute * 60
        add_minutes(monitor, ts, 1, main=99, ac_w=120 if minute < 210 else 20,
                    packs=99 if minute % 5 == 0 else None, clear=False)
        monitor._full_charge_history("MAIN", ts + 61)
    end = start + 235 * 60 + 61
    by_minute = monitor._full_charge_history("MAIN", end + 61)["last_full_ts"]
    monitor._FULL_CHARGE_SCAN.clear()
    cold = monitor._full_charge_history("MAIN", end + 61)["last_full_ts"]
    assert cold == start + 234 * 60 and by_minute == cold


def test_a_scan_reads_back_to_the_draw_but_no_further_than_a_safety_bound(monitor):
    start = NOW - 2 * 86400
    _on_ticks(monitor, start - 300, start + 40 * 3600)               # grid charging on throughout
    _drew(monitor, start)                                             # then a slow top-off, 120 W
    add_minutes(monitor, start + 60, 39 * 60, main=99, ac_w=120, packs=99, clear=False)
    calls = []
    real = monitor.state.energy.full_charge_evidence
    monitor.state.energy.full_charge_evidence = lambda sn, since, until: calls.append(since) or real(sn, since, until)
    for later in (3 * 3600, 38 * 3600):
        monitor._FULL_CHARGE_SCAN.clear()
        assert monitor._full_charge_history("MAIN", start + later)["draw_ts"] == start
        monitor._full_charge_history("MAIN", start + later + 120)
    lookback = monitor.full_charge.LOOKBACK_DAYS * 86400
    assert calls == [start + 3 * 3600 - lookback, start,
                     start + 38 * 3600 - lookback, start + 38 * 3600 + 120 - monitor.full_charge.MAX_RUN_S]
    # Once grid charging is off there is no draw to carry.
    monitor.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": start + 39 * 3600, "mode": "active", "action": "off"}, executed=True)
    monitor._FULL_CHARGE_SCAN.clear()
    assert monitor._full_charge_history("MAIN", start + 39 * 3600 + 60)["draw_ts"] is None


async def _run_then(monitor, monkeypatch, **cfg):
    """A full-charge run with its ON executed, then the smart-charge settings changed."""
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"] is not None
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), **cfg}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 300)
    return await monitor._smart_charge_evaluate(device_sn="MAIN")


async def test_test_mode_mid_run_holds_the_car_while_the_plug_was_last_switched_on(monitor, monkeypatch):
    await _run_then(monitor, monkeypatch, mode="test")
    assert [call.args for call in monitor.toggle.await_args_list] == [("test-plug", True)]   # nothing switched
    status = monitor._full_charge_status("MAIN")
    assert status["plug_left_on"] is True and status["stopping"] is True and status["dry_run"] is True
    assert status["reason"].startswith("full charge cut short with the grid plug on")
    assert monitor._full_charge_car_hold("MAIN") is not None
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 90)[0] is True
    assert state_file(monitor)["run"] is None
    # At most a week.
    advance(monitor, monkeypatch, NOW + 300 + 7 * 86400 - 60)
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 300 + 7 * 86400)
    assert monitor._full_charge_car_hold("MAIN") is None and state_file(monitor)["plug_left_on_ts"] is None


async def test_an_off_executed_since_ends_the_wait(monitor, monkeypatch):
    await _run_then(monitor, monkeypatch, mode="test")
    assert monitor._full_charge_car_hold("MAIN") is not None
    monitor.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": NOW + 600, "mode": "active", "action": "off"}, executed=True)
    advance(monitor, monkeypatch, NOW + 660)
    assert monitor._full_charge_car_hold("MAIN") is None and state_file(monitor)["plug_left_on_ts"] is None


async def test_a_run_paused_with_its_plug_off_does_not_hold_the_car_in_test_mode(monitor, monkeypatch):
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    _hold(monitor, monkeypatch, True)
    advance(monitor, monkeypatch, NOW + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off"
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "test"}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 600)
    assert monitor._full_charge_car_hold("MAIN") is None


@pytest.mark.parametrize("cfg", [{"mode": "off"}, {"kasa_device_host": None}])
async def test_grid_charging_off_past_its_week_still_holds_the_car_while_the_plug_was_on(monitor, monkeypatch, cfg):
    # The run started 8 days into the due period: the week without a grid
    # run is over, but the plug's last command was ON.
    monitor.full_charge.update_state("MAIN", {"due_since": NOW - 8 * 86400})
    await _run_then(monitor, monkeypatch, **cfg)
    status = monitor._full_charge_status("MAIN")
    assert status["car_released"] is False and status["plug_left_on"] is True
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 300 + 7 * 86400)
    assert monitor._full_charge_car_hold("MAIN") is None


async def test_a_new_run_ends_the_wait_and_holds_the_car_itself(monitor, monkeypatch):
    await _run_then(monitor, monkeypatch, mode="test")
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "active"}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and state_file(monitor)["run"] is not None
    status = monitor._full_charge_status("MAIN")
    assert status["plug_left_on"] is False and status["state"] == "charging"
    assert status["reason"].startswith("full charge: charging to 100%")


async def test_a_stop_because_the_packs_went_quiet_is_titled_truthfully(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW, 30, main=99, ac_w=900, packs=90)
    add_minutes(monitor, NOW + 1800, 120, main=99, ac_w=900, packs=None)
    add_minutes(monitor, NOW + 9000, 30, main=100, ac_w=0, packs=None)
    advance(monitor, monkeypatch, NOW + 10500)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    rows = [e for e in monitor._full_charge_events("MAIN", NOW + 10600) if e["kind"] == "full_charge_failed"]
    assert rows[-1]["title"] == "Full charge stopped: 100% could not be confirmed (pack readings missing)"
    full = monitor._full_charge_for_alerts({"device_sn": "MAIN"})
    config = monitor.alerts.default_config()
    alert = monitor.alerts.conditions({"full_charge": full}, config)["full_charge_failed"]
    assert alert.title == "Full charge stopped: 100% could not be confirmed (pack readings missing)"


def _charge_check_minutes(mod, start, count, *, ac_w, solar_w):
    """Fresh minute rows the charge check reads (AC input, sun, source time)."""
    with mod.state.energy._conn() as c:
        for i in range(count):
            ts = start + i * 60
            c.execute("INSERT OR REPLACE INTO samples (device_sn, bucket, last_battery_pct, last_ac_input_w,"
                      " ac_input_wh, last_solar_w, last_input_w, last_source_ts)"
                      " VALUES ('MAIN', ?, 90, ?, ?, ?, ?, ?)",
                      (ts, ac_w, ac_w / 60, solar_w, ac_w + solar_w, ts + 55))


def _soc(monitor, pct):
    monitor.state.last_status["battery_percent"] = pct
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": pct} for i in range(5)]


@pytest.mark.parametrize(("soc", "solar_w", "status"), [
    (90, 600, "solar"),            # the panels give at least what the grid stores (450 W here)
    (96, 300, "solar"),            # near the top the battery takes little
    (90, 300, "not_charging"),     # weaker sun further from full: a dead charger is reported
    (90, 0, "not_charging"),       # and at night
])
async def test_no_ac_input_during_a_full_charge_is_expected_only_while_the_sun_covers_it(
        monitor, monkeypatch, soc, solar_w, status):
    monkeypatch.setattr(monitor.kasa_client, "status", AsyncMock(return_value={"is_on": True}))
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor._FULL_CHARGE_PLANNED["MAIN"]["stored_w"] == pytest.approx(450.0)
    _soc(monitor, soc)
    _charge_check_minutes(monitor, NOW, 10, ac_w=0, solar_w=solar_w)
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "charging" and plan.action == "on"
    assert plan.charge_verification["status"] == status
    assert any("0 W AC input" in w for w in plan.warnings) is (status == "not_charging")


async def test_a_dead_charger_in_weak_sun_far_from_full_is_reported_all_day(monitor, monkeypatch):
    # The run starts at 90% and the charger is dead (AC 0 W) with 300 W of
    # sun, which cannot cover what the battery takes at 90%.
    monkeypatch.setattr(monitor.kasa_client, "status", AsyncMock(return_value={"is_on": True}))
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    _charge_check_minutes(monitor, NOW, 181, ac_w=0, solar_w=300)
    for minutes in (10, 60, 180):
        advance(monitor, monkeypatch, NOW + minutes * 60)
        plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
        assert plan.full_charge["state"] == "charging", minutes
        assert plan.charge_verification["status"] == "not_charging", minutes
        assert any("0 W AC input" in w for w in plan.warnings), minutes


async def test_the_planners_own_charge_with_the_setting_on_and_not_due_is_checked_as_before(monitor, monkeypatch):
    monkeypatch.setattr(monitor.kasa_client, "status", AsyncMock(return_value={"is_on": True}))
    add_minutes(monitor, NOW - 3 * 3600, 2)                  # a full charge this afternoon: not due
    monitor.planner_action = "on"
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and plan.full_charge["due"] is False and plan.full_charge["state"] == "idle"
    _soc(monitor, 96)
    _charge_check_minutes(monitor, NOW, 10, ac_w=0, solar_w=600)
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.charge_verification["status"] == "not_charging"


async def test_a_full_charge_at_99_percent_and_more_taking_nothing_is_full_not_a_fault(monitor, monkeypatch):
    monkeypatch.setattr(monitor.kasa_client, "status", AsyncMock(return_value={"is_on": True}))
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.state.last_status["battery_percent"] = 99
    monitor.state.battery_packs_by_sn["MAIN"] = [{"deviceSn": f"PACK-{i}", "rb": 99} for i in range(5)]
    _charge_check_minutes(monitor, NOW, 10, ac_w=0, solar_w=0)
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "charging" and plan.charge_verification["status"] == "full"


async def test_with_the_setting_off_the_charge_check_still_warns_in_the_sun(monitor, monkeypatch):
    monkeypatch.setattr(monitor.kasa_client, "status", AsyncMock(return_value={"is_on": True}))
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False},
                                    device_sn="MAIN")
    monitor.planner_action = "on"
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    _charge_check_minutes(monitor, NOW, 10, ac_w=0, solar_w=600)
    advance(monitor, monkeypatch, NOW + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.charge_verification["status"] == "not_charging"


async def test_a_manual_hold_before_any_run_frees_the_car_after_a_week(monitor, monkeypatch):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "lg_interlock_enabled": True,
                                     "lg_manual_hold": True}, device_sn="MAIN")
    _hold(monitor, monkeypatch, True)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["state"] == "scheduled" and state_file(monitor)["run"] is None
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 7 * 86400 + 600)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.full_charge["car_released"] is True
    assert monitor._full_charge_car_hold("MAIN") is None
    assert monitor._full_charge_status("MAIN")["reason"] == (
        "full charge due: grid charging is on hold, so the car is charging again")


def test_turning_the_setting_on_closes_the_old_balance_window(monitor, monkeypatch):
    # The old rule opens its window (calendar trigger); the setting goes on
    # for 8 days; when it goes off again the old rule starts a fresh window
    # rather than finding an 8-day-old one and giving up at once.
    add_minutes(monitor, NOW - 49 * 86400, 2)
    off = {**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False}
    calendar_only = {**_own_rule(monitor), "balance_spread_trigger_pp": 0}
    monitor.smart_charge.set_config(off, device_sn="MAIN")
    assert monitor._balance_due_for("MAIN", calendar_only, 99)[0] is True
    monitor.smart_charge.set_config({**off, "full_charge_enabled": True}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 3600)
    monitor._balance_due_for("MAIN", calendar_only, 99)
    monitor.smart_charge.set_config(off, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 8 * 86400)
    due, _days, _spread, stalled, _held = monitor._balance_due_for("MAIN", calendar_only, 99)
    assert due is True and stalled is None


async def test_the_car_tick_says_it_waits_for_grid_charging_to_switch_off(monitor, monkeypatch, isolated_data):
    monkeypatch.setattr(monitor.solar_charge, "CONFIG_PATH", str(isolated_data / "solar_charge.json"))
    monkeypatch.setattr(monitor.solar_charge, "OVERLOAD_STATE_PATH", str(isolated_data / "overload.json"))
    monitor.solar_charge.set_config({**monitor.solar_charge.DEFAULT_CONFIG, "mode": "active",
                                     "kasa_device_host": "car-plug"}, device_sn="MAIN")
    monkeypatch.setattr(monitor.kasa_client, "status", AsyncMock(return_value={"is_on": False, "power_w": 0.0}))
    monitor.state.last_status.update({"ac_input_w": 0, "solar_input_w": 0, "output_power_w": 400,
                                      "input_power_w": 0})
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    monitor.toggle.return_value = {"is_on": True}                 # the OFF at full is not confirmed
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.state.last_update_ts = NOW + 3600 + 239
    plan = await monitor._solar_charge_evaluate(record=False, device_sn="MAIN")
    assert plan.action in ("off", "skip")                         # "skip": the car plug is already off
    assert plan.reason.endswith("car charging held OFF until grid charging is confirmed off")


# ---------- after the round-4 review ----------
async def test_a_full_charge_whose_off_was_never_sent_is_reported_after_half_an_hour(monitor, monkeypatch):
    # Full, and a page sees it; no planner tick sends the OFF (ticks that
    # skip control: inputs unavailable, a weather error).
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    status = monitor._full_charge_status("MAIN")
    assert status["stopping"] is True and monitor._full_charge_car_hold("MAIN") is not None
    assert state_file(monitor)["run"].get("off_pending_since") is None
    advance(monitor, monkeypatch, NOW + 3600 + 1799)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None
    advance(monitor, monkeypatch, NOW + 3600 + 1800)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] == NOW + 3600


def test_a_give_up_whose_off_was_never_sent_is_reported_from_the_give_up(monitor, monkeypatch):
    monitor.full_charge.update_state("MAIN", {"run": {
        "started_ts": NOW - 30 * 3600, "estimate_h": 16.0, "failed_ts": NOW - 1800,
        "failed_reason": "full charge stopped: could not reach 100% in 24 h of charging; trying again on Sep 29"}})
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] == NOW - 1800
    advance(monitor, monkeypatch, NOW - 1)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None


async def test_a_handed_over_plug_the_planner_switches_on_again_is_no_fault(monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    stop = NOW + monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"]) + 1
    monitor.planner_action = "on"
    advance(monitor, monkeypatch, stop)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.full_charge.handed_over(state_file(monitor)["run"])
    monitor.planner_action = "off"
    monitor.toggle.return_value = {"is_on": True}                 # one OFF not confirmed
    advance(monitor, monkeypatch, stop + 3600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"]["off_pending_since"] == stop + 3600
    monitor.planner_action = "on"                                 # the planner charges again: confirmed ON
    for minutes in range(5, 45, 5):
        advance(monitor, monkeypatch, stop + 3600 + minutes * 60)
        plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and "off_pending_since" not in state_file(monitor)["run"]
    alert = monitor._full_charge_for_alerts({"device_sn": "MAIN"})
    assert alert["plug_stuck_ts"] is None
    assert "full_charge_plug" not in monitor.alerts.conditions({"full_charge": alert}, monitor.alerts.default_config())
    assert monitor._full_charge_car_hold("MAIN") is not None          # the plug is on: the car still waits
    # The next OFF the plug does not confirm starts the count again.
    monitor.planner_action = "off"
    advance(monitor, monkeypatch, stop + 3600 + 45 * 60)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"]["off_pending_since"] == stop + 3600 + 45 * 60


def test_minute_scans_agree_with_a_cold_scan_when_main_dips_to_98_long_after_the_draw(monitor):
    # Grid on throughout: an hour at 900 W (main 99, packs 98), 140 minutes
    # at 120 W, main at 98 for 30 minutes, 120 W at 99 to minute 320, then
    # 25 quiet minutes at 20 W with all at 99%.
    start = NOW - 2 * 86400
    _on_ticks(monitor, start - 300, start + 400 * 60)
    add_minutes(monitor, start, 60, main=99, ac_w=900, packs=98, clear=False)
    monitor._FULL_CHARGE_SCAN.clear()
    monitor._full_charge_history("MAIN", start + 3600)
    for minute in range(60, 345):
        ts = start + minute * 60
        main = 98 if 200 <= minute < 230 else 99
        add_minutes(monitor, ts, 1, main=main, ac_w=120 if minute < 320 else 20,
                    packs=99 if minute % 5 == 0 else None, clear=False)
        monitor._full_charge_history("MAIN", ts + 61)
    end = start + 345 * 60 + 61
    by_minute = monitor._full_charge_history("MAIN", end + 61)["last_full_ts"]
    monitor._FULL_CHARGE_SCAN.clear()
    cold = monitor._full_charge_history("MAIN", end + 61)["last_full_ts"]
    assert cold == start + 344 * 60 and by_minute == cold


def _car_days(monitor, monkeypatch, isolated_data, days):
    monkeypatch.setattr(monitor.solar_charge, "CONFIG_PATH", str(isolated_data / "solar_charge.json"))
    monitor.solar_charge.set_config({**monitor.solar_charge.DEFAULT_CONFIG, "balance_max_window_days": days},
                                    device_sn="MAIN")


async def _handed_over(monitor, monkeypatch):
    """A run given up while the planner wanted to charge: the planner has the plug."""
    _clocked_planner(monitor, monkeypatch)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    stop = NOW + monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"]) + 1
    monitor.planner_action = "on"
    advance(monitor, monkeypatch, stop)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.full_charge.handed_over(state_file(monitor)["run"])
    return stop


def test_the_car_hold_without_a_grid_run_lasts_balance_max_window_days(monitor, monkeypatch, isolated_data):
    _car_days(monitor, monkeypatch, isolated_data, 3)
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "off"}, device_sn="MAIN")
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 3 * 86400 - 60)
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 3 * 86400)
    assert monitor._full_charge_car_hold("MAIN") is None


async def test_a_handed_over_run_left_on_by_test_mode_waits_balance_max_window_days(monitor, monkeypatch,
                                                                                     isolated_data):
    # The planner's charge, not the full charge's own: no OFF is sent, and
    # the car waits while the plug was last switched on, at most the window.
    _car_days(monitor, monkeypatch, isolated_data, 3)
    stop = await _handed_over(monitor, monkeypatch)
    advance(monitor, monkeypatch, stop + 60)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    assert {call.args for call in monitor.toggle.await_args_list} == {("test-plug", True)}
    status = monitor._full_charge_status("MAIN")
    assert status["plug_left_on"] is True and status["plug_off_unconfirmed"] is False
    advance(monitor, monkeypatch, stop + 60 + 3 * 86400 - 60)
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, stop + 60 + 3 * 86400)
    assert monitor._full_charge_car_hold("MAIN") is None


async def test_turning_the_setting_off_and_on_again_does_not_bring_back_a_plug_left_on(monitor, monkeypatch):
    stop = await _handed_over(monitor, monkeypatch)
    advance(monitor, monkeypatch, stop + 60)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    assert monitor._full_charge_status("MAIN")["plug_left_on"] is True
    advance(monitor, monkeypatch, stop + 120)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False})
    advance(monitor, monkeypatch, stop + 180)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": True})
    assert monitor._full_charge_status("MAIN")["plug_left_on"] is False
    assert monitor._full_charge_car_hold("MAIN") is None


async def _run_then_post(monitor, monkeypatch, **body):
    """A full-charge run with its ON executed, then the settings saved five minutes later."""
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"] is not None
    advance(monitor, monkeypatch, NOW + 300)
    return await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), **body})


@pytest.mark.parametrize("mode", ["test", "off"])
async def test_leaving_active_mode_mid_run_switches_its_plug_off_once_and_frees_the_car(monitor, monkeypatch,
                                                                                       mode):
    await _run_then_post(monitor, monkeypatch, mode=mode)
    assert [call.args for call in monitor.toggle.await_args_list] == [("test-plug", True), ("test-plug", False)]
    row = monitor.state.energy.smart_charge_decision("MAIN", NOW + 300)
    assert (row["mode"], row["action"], row["executed"]) == ("active", "off", True)
    assert row["reason"] == monitor.full_charge.LEFT_ACTIVE_REASON
    entry = state_file(monitor)
    assert entry["run"] is None and entry["ended_ts"] == NOW + 300
    assert entry["plug_off_unconfirmed_ts"] is None and entry["plug_left_on_ts"] is None
    status = monitor._full_charge_status("MAIN")
    assert status["plug_left_on"] is False and status["stopping"] is False
    # Nothing else is switched while smart charge is out of active mode.
    for minutes in (5, 60, 600):
        advance(monitor, monkeypatch, NOW + 300 + minutes * 60)
        await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert len(monitor.toggle.await_args_list) == 2
    held = monitor._full_charge_car_hold("MAIN")
    if mode == "test":
        assert held is None                       # a dry run holds nothing (decision 5)
    else:                                         # grid charging off: up to a week for the sun (decision 2)
        assert held is not None and held["state"] == "waiting_for_sun" and held["plug_left_on"] is False


async def test_back_in_active_mode_within_the_hour_no_charge_starts_before_it_is_up(monitor, monkeypatch):
    await _run_then_post(monitor, monkeypatch, mode="test")
    advance(monitor, monkeypatch, NOW + 900)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "active"})
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "scheduled"
    assert plan.full_charge["starts_ts"] == NOW + 300 + 3600
    assert monitor.planner_calls[-1]["charge_not_before_ts"] == NOW + 300 + 3600
    advance(monitor, monkeypatch, NOW + 300 + 3600 + 1)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and plan.full_charge["state"] == "charging"


@pytest.mark.parametrize("plug", [{"is_on": True}, RuntimeError("plug unreachable")])
async def test_an_off_the_plug_does_not_confirm_keeps_the_car_held_until_it_is_off(monitor, monkeypatch, plug):
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    if isinstance(plug, Exception):
        monitor.toggle.side_effect = plug
    else:
        monitor.toggle.return_value = plug
    advance(monitor, monkeypatch, NOW + 300)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    assert monitor.toggle.await_args_list[-1].args == ("test-plug", False)
    assert monitor.state.energy.smart_charge_decision("MAIN", NOW + 300)["executed"] is False
    entry = state_file(monitor)
    assert entry["run"] is None and entry["plug_off_unconfirmed_ts"] == NOW + 300
    status = monitor._full_charge_status("MAIN")
    assert status["plug_left_on"] is True and status["plug_off_unconfirmed"] is True and status["stopping"] is True
    assert status["reason"] == monitor.full_charge.PLUG_STILL_ON_REASON
    page = monitor.api_smart_charge_get("MAIN")["full_charge"]
    assert page["plug_off_unconfirmed"] is True and "it is still on" in page["reason"]
    assert monitor._full_charge_car_hold("MAIN") is not None
    advance(monitor, monkeypatch, NOW + 300 + 1799)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None
    advance(monitor, monkeypatch, NOW + 300 + 1800)
    alert = monitor._full_charge_for_alerts({"device_sn": "MAIN"})
    assert alert["plug_stuck_ts"] == NOW + 300
    assert "full_charge_plug" in monitor.alerts.conditions({"full_charge": alert}, monitor.alerts.default_config())
    # No week's limit: as far as anything confirmed, the plug is still on.
    advance(monitor, monkeypatch, NOW + 300 + 9 * 86400)
    await monitor._smart_charge_evaluate(device_sn="MAIN")              # test mode: switches nothing
    assert monitor._full_charge_car_hold("MAIN") is not None
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] == NOW + 300
    # An OFF that executes (smart charge active again) ends the wait.
    monitor.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": NOW + 300 + 9 * 86400 + 60, "mode": "active", "action": "off"}, executed=True)
    advance(monitor, monkeypatch, NOW + 300 + 9 * 86400 + 120)
    assert monitor._full_charge_car_hold("MAIN") is None and state_file(monitor)["plug_off_unconfirmed_ts"] is None


async def test_a_new_run_or_the_setting_off_ends_the_wait_for_an_unconfirmed_off(monitor, monkeypatch):
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.toggle.return_value = {"is_on": True}
    advance(monitor, monkeypatch, NOW + 300)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    assert state_file(monitor)["plug_off_unconfirmed_ts"] == NOW + 300
    # The setting off and on again: the stamp does not come back.
    advance(monitor, monkeypatch, NOW + 360)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": False})
    advance(monitor, monkeypatch, NOW + 420)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "full_charge_enabled": True})
    assert state_file(monitor)["plug_off_unconfirmed_ts"] is None
    assert monitor._full_charge_car_hold("MAIN") is None


async def test_a_new_run_ends_the_wait_for_an_unconfirmed_off_and_holds_the_car_itself(monitor, monkeypatch):
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.toggle.return_value = {"is_on": True}
    advance(monitor, monkeypatch, NOW + 300)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    advance(monitor, monkeypatch, NOW + 600)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "active"})
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and state_file(monitor)["run"] is not None
    status = monitor._full_charge_status("MAIN")
    assert status["plug_off_unconfirmed"] is False and status["state"] == "charging"
    assert state_file(monitor)["plug_off_unconfirmed_ts"] is None


async def test_turning_the_setting_off_in_active_mode_sends_no_off_of_its_own(monitor, monkeypatch):
    # The planner carries on with the plug as one run (as before).
    await _run_then_post(monitor, monkeypatch, full_charge_enabled=False)
    assert [call.args for call in monitor.toggle.await_args_list] == [("test-plug", True)]
    assert monitor.state.energy.smart_charge_decision("MAIN", NOW + 300) is None
    entry = state_file(monitor)
    assert entry["run"] is None and entry["ended_ts"] is None


# ---------- after the round-5 review ----------
def _planner_in_its_mode(monitor, monkeypatch):
    """Plans stamped at the time they are made and with the config's mode, as
    the real planner does (the fixture's planner always says 'active')."""
    _clocked_planner(monitor, monkeypatch)
    inner = monitor.smart_charge.compute_plan

    def planner(**kwargs):
        plan = inner(**kwargs)
        plan.mode = kwargs["config"]["mode"]
        return plan

    monkeypatch.setattr(monitor.smart_charge, "compute_plan", planner)


def _commands(monitor):
    """The executed active plug commands in the decision table, oldest first."""
    with monitor.state.energy._conn() as c:
        return [tuple(row) for row in c.execute(
            "SELECT decided_at, action FROM smart_charge_decisions WHERE device_sn='MAIN' "
            "AND mode='active' AND executed=1 AND action IN ('on','off') ORDER BY decided_at")]


def _plug(monitor, monkeypatch):
    """A plug that keeps its state; returns that state and an event the test can hold an ON at."""
    plug = {"on": False, "hold_on": None, "holding": asyncio.Event()}

    async def set_state(host, on):
        if on and plug["hold_on"] is not None:
            plug["holding"].set()
            await plug["hold_on"].wait()
        plug["on"] = on
        return {"is_on": on}

    monkeypatch.setattr(monitor.kasa_client, "set_state", set_state)
    return plug


async def test_a_tick_in_the_same_second_as_the_settings_off_keeps_it_and_the_hours_pause(monitor, monkeypatch):
    # The save wakes the planner loop at once; with a quick plug its tick
    # falls in the OFF's second. It must not replace the OFF's row.
    _planner_in_its_mode(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")                   # the run's ON at NOW
    advance(monitor, monkeypatch, NOW + 300)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})   # the one OFF
    await monitor._smart_charge_evaluate(device_sn="MAIN")                   # the woken tick, same second
    row = monitor.state.energy.smart_charge_decision("MAIN", NOW + 300)
    assert (row["mode"], row["action"], row["executed"]) == ("active", "off", True)
    assert row["reason"] == monitor.full_charge.LEFT_ACTIVE_REASON
    assert monitor.state.energy.smart_charge_decision("MAIN", NOW + 301)["mode"] == "test"
    assert _commands(monitor) == [(NOW, "on"), (NOW + 300, "off")]
    assert monitor._smart_charge_elapsed_on_seconds("MAIN", since=NOW + 300, until=NOW + 900) == 0
    # Back in active mode 15 minutes later: no charge before the hour is up.
    advance(monitor, monkeypatch, NOW + 900)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "active"})
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["starts_ts"] == NOW + 300 + 3600
    assert monitor.planner_calls[-1]["charge_not_before_ts"] == NOW + 300 + 3600
    assert [call.args[1] for call in monitor.toggle.await_args_list] == [True, False, False]


async def test_a_tick_row_written_after_the_settings_off_still_sorts_before_it(monitor, monkeypatch):
    # The tick's ON went out first (it held the plug), but Claude's narration
    # delays its row until after the settings change has written its OFF,
    # in the same second: the OFF must still be the last command.
    import claude_narrator

    _planner_in_its_mode(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")                   # the run's ON at NOW
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "claude_enabled": True},
                                    device_sn="MAIN")
    monkeypatch.setattr(claude_narrator, "has_usable_key", lambda: True)
    narrating, narrated = asyncio.Event(), asyncio.Event()

    async def narrate(plan):
        narrating.set()
        await narrated.wait()
        return "narration"

    monkeypatch.setattr(monitor, "_smart_charge_narrate", narrate)
    advance(monitor, monkeypatch, NOW + 300)
    tick = asyncio.create_task(monitor._smart_charge_evaluate(device_sn="MAIN"))
    await narrating.wait()                                                   # its ON is done, its row not yet
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    narrated.set()
    await tick
    assert _commands(monitor) == [(NOW, "on"), (NOW + 300, "on"), (NOW + 301, "off")]
    assert monitor._full_charge_last_command_on("MAIN", NOW + 300, NOW + 400) is False
    advance(monitor, monkeypatch, NOW + 900)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "active"})
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["starts_ts"] == NOW + 301 + 3600


async def test_a_settings_off_waits_for_the_tick_command_on_the_wire_and_goes_after_it(monitor, monkeypatch):
    _planner_in_its_mode(monitor, monkeypatch)
    plug = _plug(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")                   # the run's ON at NOW
    plug["hold_on"] = asyncio.Event()
    advance(monitor, monkeypatch, NOW + 300)
    tick = asyncio.create_task(monitor._smart_charge_evaluate(device_sn="MAIN"))
    await plug["holding"].wait()                                             # the tick's ON is on the wire
    advance(monitor, monkeypatch, NOW + 301)
    post = asyncio.create_task(_post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"}))
    await asyncio.sleep(0.05)                                                # the save goes as far as it can
    plug["hold_on"].set()
    await tick
    await post
    assert plug["on"] is False
    assert _commands(monitor) == [(NOW, "on"), (NOW + 300, "on"), (NOW + 301, "off")]
    for minutes in (1, 40, 600):
        advance(monitor, monkeypatch, NOW + 301 + minutes * 60)
        await monitor._smart_charge_evaluate(device_sn="MAIN")               # test mode: switches nothing
        assert plug["on"] is False and monitor._full_charge_car_hold("MAIN") is None


@pytest.mark.parametrize("full_charge_enabled", [True, False])
async def test_a_tick_sends_nothing_once_smart_charge_has_left_active_mode(monitor, monkeypatch,
                                                                           full_charge_enabled):
    # The save lands while the tick works out its plan, before it switches
    # the plug: the tick then sends no command (with the setting off, the
    # planner's own charge: the race main had for any mode change).
    _planner_in_its_mode(monitor, monkeypatch)
    plug = _plug(monitor, monkeypatch)
    monitor.planner_action = "on"
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"),
                                     "full_charge_enabled": full_charge_enabled}, device_sn="MAIN")
    await monitor._smart_charge_evaluate(device_sn="MAIN")                   # ON at NOW
    assert plug["on"] is True

    async def save_mid_tick(*args, **kwargs):
        await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})

    monitor._update_daily_summary.side_effect = save_mid_tick
    advance(monitor, monkeypatch, NOW + 300)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on"
    assert plan.reason.endswith("; smart charge left automatic mode, so no plug command was sent")
    if full_charge_enabled:
        # The save's own OFF ended the run; the tick did not switch it back
        # on (its row, written after that OFF, takes the next second).
        assert plug["on"] is False
        assert _commands(monitor) == [(NOW, "on"), (NOW + 300, "off")]
        row = monitor.state.energy.smart_charge_decision("MAIN", NOW + 301)
    else:
        assert plug["on"] is True and _commands(monitor) == [(NOW, "on")]   # left as it was, as before
        row = monitor.state.energy.smart_charge_decision("MAIN", NOW + 300)
    assert (row["mode"], row["action"], row["executed"]) == ("active", "on", False)


async def test_an_on_the_plug_does_not_take_after_a_hand_over_keeps_the_count_for_its_unconfirmed_off(
        monitor, monkeypatch):
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    stop = NOW + monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"]) + 1
    monitor.planner_action = "on"
    advance(monitor, monkeypatch, stop)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor.full_charge.handed_over(state_file(monitor)["run"])
    monitor.planner_action = "off"
    monitor.toggle.return_value = {"is_on": True}                 # the planner's OFF is not confirmed
    advance(monitor, monkeypatch, stop + 3600)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"]["off_pending_since"] == stop + 3600
    monitor.planner_action = "on"                                 # the planner's ON never reaches the plug
    monitor.toggle.side_effect = RuntimeError("plug unreachable")
    for minutes in range(5, 35, 5):
        advance(monitor, monkeypatch, stop + 3600 + minutes * 60)
        plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and state_file(monitor)["run"]["off_pending_since"] == stop + 3600
    alert = monitor._full_charge_for_alerts({"device_sn": "MAIN"})
    assert alert["plug_stuck_ts"] == stop + 3600
    assert "full_charge_plug" in monitor.alerts.conditions({"full_charge": alert}, monitor.alerts.default_config())


@pytest.mark.parametrize("cleared", ["", None])
async def test_a_save_that_also_clears_the_plug_sends_the_off_to_the_plug_that_was_charging(monitor, monkeypatch,
                                                                                            cleared):
    await _run_then_post(monitor, monkeypatch, mode="test", kasa_device_host=cleared)
    assert monitor.smart_charge.get_config("MAIN")["kasa_device_host"] is None
    assert [call.args for call in monitor.toggle.await_args_list] == [("test-plug", True), ("test-plug", False)]
    row = monitor.state.energy.smart_charge_decision("MAIN", NOW + 300)
    assert (row["action"], row["executed"]) == ("off", True)
    assert state_file(monitor)["plug_off_unconfirmed_ts"] is None
    assert monitor._full_charge_car_hold("MAIN") is None


async def test_leaving_active_mode_keeps_the_time_of_an_earlier_unconfirmed_off(monitor, monkeypatch):
    # Full; the tick's OFF is not confirmed; then smart charge leaves active
    # mode and that OFF is not confirmed either: the alert counts from the first.
    _clocked_planner(monitor, monkeypatch)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 3)
    monitor.toggle.return_value = {"is_on": True}
    advance(monitor, monkeypatch, NOW + 3600 + 240)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"]["off_pending_since"] == NOW + 3840
    advance(monitor, monkeypatch, NOW + 3600 + 900)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    assert monitor.toggle.await_args_list[-1].args == ("test-plug", False)
    entry = state_file(monitor)
    assert entry["run"] is None and entry["plug_off_unconfirmed_ts"] == NOW + 3840
    advance(monitor, monkeypatch, NOW + 3840 + 1799)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] is None
    advance(monitor, monkeypatch, NOW + 3840 + 1800)
    assert monitor._full_charge_for_alerts({"device_sn": "MAIN"})["plug_stuck_ts"] == NOW + 3840


async def test_leaving_active_mode_keeps_a_give_up_that_waited_for_its_off(monitor, monkeypatch):
    _clocked_planner(monitor, monkeypatch)
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    stop = NOW + monitor.full_charge.run_limit_s(plan.full_charge["estimate_h"]) + 1
    monitor.toggle.return_value = {"is_on": True}                 # the give-up's OFF is not confirmed
    advance(monitor, monkeypatch, stop)
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert state_file(monitor)["run"]["failed_ts"] == stop and state_file(monitor)["failed_ts"] is None
    monitor.toggle.return_value = {"is_on": False}                # the settings change's OFF is
    advance(monitor, monkeypatch, stop + 300)
    await _post(monitor, {**monitor.smart_charge.get_config("MAIN"), "mode": "test"})
    entry = state_file(monitor)
    assert entry["run"] is None and entry["failed_ts"] == stop
    assert entry["failed_reason"].startswith("full charge stopped: could not reach 100%")
    advance(monitor, monkeypatch, stop + 600)
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "could_not_finish" and status["due"] is False
    assert status["due_ts"] == stop + monitor.full_charge.RETRY_AFTER_S
    assert monitor._full_charge_events("MAIN", stop + 600)[-1]["kind"] == "full_charge_failed"
    alert = monitor._full_charge_for_alerts({"device_sn": "MAIN"})
    assert "full_charge_failed" in monitor.alerts.conditions({"full_charge": alert}, monitor.alerts.default_config())
