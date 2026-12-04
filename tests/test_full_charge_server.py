"""Periodic full charge in the server: the plug hand-over, the car hold, the
settings, history and what the pages show."""
from __future__ import annotations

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


def add_minutes(mod, start, count, main=100, ac_w=0, packs=100):
    with mod.state.energy._conn() as c:
        for i in range(count):
            ts = start + i * 60
            c.execute("INSERT OR REPLACE INTO samples (device_sn, bucket, last_battery_pct, last_ac_input_w)"
                      " VALUES ('MAIN', ?, ?, ?)", (ts, main, ac_w))
            if i % 5 == 0 and packs is not None:
                for p in range(5):
                    c.execute("INSERT OR REPLACE INTO battery_packs (ts, parent_sn, pack_sn, soc_pct)"
                              " VALUES (?, 'MAIN', ?, ?)", (ts, f"PACK-{p}", packs))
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
    assert plan.action == "off" and plan.reason.startswith("AC not needed")
    assert plan.full_charge["state"] == "idle" and plan.full_charge["due"] is False
    entry = state_file(monitor)
    assert entry["run"] is None and entry["completed_ts"] == NOW + 3600
    assert entry["ended_ts"] == NOW + 3600 + 240
    assert monitor.toggle.await_args_list[-1].args == ("test-plug", False)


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
    monitor.forecast["forecast"][12]["predicted_soc"] = 100.0
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "waiting_for_sun"
    assert "waiting for the sun on" in plan.reason
    assert state_file(monitor)["run"] is None
    assert monitor._full_charge_car_hold("MAIN") is not None


async def test_a_learned_ceiling_below_100_does_not_start_it(monitor):
    monitor.forecast["charge_ceiling_pct"] = 91.0
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "off" and plan.full_charge["state"] == "could_not_finish"
    assert "91%" in plan.reason and state_file(monitor)["run"] is None


async def test_test_mode_decides_but_keeps_no_run(monitor):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "test"},
                                    device_sn="MAIN")
    plan = await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert plan.action == "on" and plan.full_charge["state"] == "charging"
    monitor.toggle.assert_not_awaited()
    assert state_file(monitor)["run"] is None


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


def test_bms_finished_on_the_grid_counts_as_full(monitor):
    start = NOW - 3 * 86400
    monitor.state.energy.record_smart_charge_decision(
        "MAIN", {"decided_at": start - 3600, "mode": "active", "action": "on"}, executed=True)
    add_minutes(monitor, start, 25, main=99, ac_w=20, packs=99)
    assert monitor._full_charge_history("MAIN", NOW)["last_full_ts"] == start + 24 * 60
    # Without the charger switched on the same minutes are not full.
    with monitor.state.energy._conn() as c:
        c.execute("DELETE FROM smart_charge_decisions")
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
    assert monitor._balance_due_for("MAIN", _no_own_balance(monitor), 100)[0] is False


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
async def test_the_status_closes_a_run_that_reached_full_without_a_planner_tick(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    add_minutes(monitor, NOW + 3600, 2)
    advance(monitor, monkeypatch, NOW + 3600 + 300)
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "idle" and status["completed_ts"] == NOW + 3600
    entry = state_file(monitor)
    assert entry["run"] is None and entry["ended_ts"] == NOW + 3600 + 300


async def test_switching_grid_charging_off_mid_run_ends_it_and_frees_the_car_to_the_sun(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "off"}, device_sn="MAIN")
    advance(monitor, monkeypatch, NOW + 600)
    assert await monitor._smart_charge_evaluate(device_sn="MAIN") is None      # no planner tick at all
    status = monitor._full_charge_status("MAIN")
    assert status["state"] == "waiting_for_sun" and state_file(monitor)["run"] is None


async def test_test_mode_status_shows_the_run_it_would_make(monitor):
    monitor.smart_charge.set_config({**monitor.smart_charge.get_config("MAIN"), "mode": "test"},
                                    device_sn="MAIN")
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    assert monitor._full_charge_status("MAIN")["state"] == "charging"


async def test_reaching_full_wakes_the_planner_from_the_event_loop(monitor, monkeypatch):
    await monitor._smart_charge_evaluate(device_sn="MAIN")
    monitor._full_charge_history("MAIN", NOW + 100)
    monitor.state.smart_charge_wake.clear()
    add_minutes(monitor, NOW + 3600, 2)
    monitor._FULL_CHARGE_SCAN["MAIN"] = {**monitor._FULL_CHARGE_SCAN.get("MAIN", {}), "checked_at": NOW,
                                         "scanned_until": NOW + 3000, "episodes": [], "last_full_ts": None}
    monitor._full_charge_history("MAIN", NOW + 3600 + 120)
    assert monitor.state.smart_charge_wake.is_set()


def test_a_page_in_a_worker_thread_does_not_touch_the_wake_event(monitor):
    monitor.full_charge.update_state("MAIN", {"run": {"started_ts": NOW, "estimate_h": 5}})
    monitor._FULL_CHARGE_SCAN["MAIN"] = {"checked_at": NOW - 600, "scanned_until": NOW - 600,
                                         "episodes": [], "last_full_ts": None}
    add_minutes(monitor, NOW + 60, 2)
    monitor._FULL_CHARGE_SCAN["MAIN"] = {"checked_at": NOW - 600, "scanned_until": NOW - 600,
                                         "episodes": [], "last_full_ts": None}
    monitor._full_charge_history("MAIN", NOW + 200)          # no running loop here
    assert not monitor.state.smart_charge_wake.is_set()
