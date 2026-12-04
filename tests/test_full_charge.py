"""Periodic full charge: what counts as full, when it is due, and what to do while it is."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import full_charge as fc

LA = ZoneInfo("America/Los_Angeles")
PACKS = [f"PACK-{i}" for i in range(5)]      # invented serials


def at(text):
    return datetime.fromisoformat(text).timestamp()


def minutes(start, count, main=100, ac_w=0):
    return [(start + i * 60, main, ac_w) for i in range(count)]


def pack_rows(ts, socs, names=PACKS):
    return [(ts, name, soc) for name, soc in zip(names, socs, strict=True)]


T0 = at("2026-10-16T15:00:00-07:00")


# ---------- what counts as full ----------
def test_main_full_with_a_pack_short_of_100_is_not_full():
    rows = minutes(T0, 10)
    packs = pack_rows(T0 + 120, [100, 100, 99, 100, 100])
    assert fc.full_moments(rows, packs) == []


def test_main_and_every_pack_at_100_is_full_from_the_first_minute():
    rows = minutes(T0, 10, main=99) + minutes(T0 + 600, 5)
    packs = pack_rows(T0 + 600, [100] * 5)
    found = fc.full_moments(rows, packs)
    assert found[0] == T0 + 600
    assert found == [T0 + 600 + i * 60 for i in range(5)]


def test_a_pack_reading_outside_the_window_is_stale_and_left_out():
    # PACK-4 last spoke 40 minutes earlier (at 85%); the four that reported
    # around the moment all read 100.
    rows = minutes(T0, 1)
    packs = pack_rows(T0 - 2400, [85] * 5) + pack_rows(T0 + 60, [100] * 4, PACKS[:4])
    assert fc.full_moments(rows, packs) == [T0]


def test_an_old_100_does_not_cover_a_fresh_lower_reading():
    rows = minutes(T0, 1)
    packs = pack_rows(T0 - 540, [100] * 5) + pack_rows(T0 + 60, [100, 100, 100, 100, 85])
    assert fc.full_moments(rows, packs) == []


def test_main_alone_is_not_full_when_the_packs_went_quiet():
    # The device has packs (they reported within the hour) but none in the
    # last few minutes: there is nothing to say they are full.
    rows = minutes(T0, 1)
    packs = pack_rows(T0 - 1800, [100] * 5)
    assert fc.full_moments(rows, packs) == []


def test_a_unit_without_packs_is_full_on_its_own_reading():
    assert fc.full_moments(minutes(T0, 2), []) == [T0, T0 + 60]
    assert fc.full_moments(minutes(T0, 2, main=99), []) == []


def _bms(count, *, main=99, ac_w=20, pack=99, grid=True, gap_at=None):
    rows = [(T0 + i * 60, main, ac_w) for i in range(count) if i != gap_at]
    packs = [r for i in range(0, count + 5, 5) for r in pack_rows(T0 + i * 60, [pack] * 5)]
    on = [(T0 - 3600, T0 + 86400)] if grid else []
    return fc.full_moments(rows, packs, on)


def test_bms_finished_counts_after_twenty_quiet_minutes_on_the_grid():
    found = _bms(25)
    assert found[0] == T0 + 19 * 60            # the 20th quiet minute
    assert _bms(19) == []


@pytest.mark.parametrize("kwargs", [
    {"grid": False},                    # charger not switched on
    {"ac_w": 60},                       # still taking power
    {"pack": 98},                       # a pack not there yet
    {"main": 98},
    {"gap_at": 10},                     # a missing minute restarts the count
])
def test_bms_finished_needs_every_condition(kwargs):
    count = 25 if "gap_at" not in kwargs else 35
    found = _bms(count, **kwargs)
    if "gap_at" in kwargs:
        assert found and found[0] == T0 + (10 + 20) * 60    # 20 minutes counted from after the gap
    else:
        assert found == []


def test_full_moments_group_into_full_charges():
    day = 86400
    moments = [T0, T0 + 60, T0 + 4 * 3600, T0 + day, T0 + day + 60]
    assert fc.episodes(moments) == [(T0, T0 + 4 * 3600), (T0 + day, T0 + day + 60)]
    assert fc.add_moments([(T0, T0 + 60)], [T0 + 3 * 3600, T0 + 3 * day]) == [
        (T0, T0 + 3 * 3600), (T0 + 3 * day, T0 + 3 * day)]


# ---------- due ----------
def test_month_ends_clamp_to_the_last_day():
    jan31 = at("2027-01-31T10:00:00-08:00")
    assert fc.add_months(jan31, 1, LA) == at("2027-02-28T10:00:00-08:00")
    assert fc.add_months(at("2028-01-31T10:00:00-08:00"), 1, LA) == at("2028-02-29T10:00:00-08:00")
    assert fc.add_months(at("2026-11-30T10:00:00-08:00"), 3, LA) == at("2027-02-28T10:00:00-08:00")
    assert fc.add_months(at("2026-12-15T10:00:00-08:00"), 12, LA) == at("2027-12-15T10:00:00-08:00")


def test_due_keeps_the_local_clock_across_daylight_saving():
    last = at("2026-10-16T15:29:00-07:00")              # PDT
    due = fc.add_months(last, 3, LA)
    assert due == at("2027-01-16T15:29:00-08:00")       # PST, same wall clock
    assert due - last == 92 * 86400 + 3600
    spring = fc.add_months(at("2027-02-14T02:30:00-08:00"), 1, LA)
    assert datetime.fromtimestamp(spring, LA).hour == 3  # 2:30 does not exist on Mar 14


def test_due_info_never_full_is_due_once_enabled():
    now = at("2026-12-04T12:00:00-08:00")
    assert fc.due_info(enabled=True, every_months=3, last_full_ts=None, failed_ts=None, now=now, tz=LA)["due"]
    off = fc.due_info(enabled=False, every_months=3, last_full_ts=None, failed_ts=None, now=now, tz=LA)
    assert off["due"] is False


def test_due_info_follows_the_interval_and_changes_with_it():
    last = at("2026-10-16T15:29:00-07:00")
    now = at("2026-12-04T12:00:00-08:00")
    three = fc.due_info(enabled=True, every_months=3, last_full_ts=last, failed_ts=None, now=now, tz=LA)
    one = fc.due_info(enabled=True, every_months=1, last_full_ts=last, failed_ts=None, now=now, tz=LA)
    assert three["due"] is False and three["due_ts"] == at("2027-01-16T15:29:00-08:00")
    assert one["due"] is True and one["due_ts"] == at("2026-11-16T15:29:00-08:00")


def test_a_failed_attempt_waits_seven_days_unless_the_battery_got_full_since():
    last = at("2026-08-01T12:00:00-07:00")
    failed = at("2026-12-01T06:00:00-08:00")
    kwargs = {"enabled": True, "every_months": 3, "last_full_ts": last, "tz": LA}
    waiting = fc.due_info(**kwargs, failed_ts=failed, now=failed + 6 * 86400)
    assert waiting["due"] is False and waiting["retry_ts"] == failed + fc.RETRY_AFTER_S
    assert fc.due_info(**kwargs, failed_ts=failed, now=failed + 7 * 86400)["due"] is True
    later_full = {**kwargs, "last_full_ts": failed + 3600}
    assert fc.due_info(**later_full, failed_ts=failed, now=failed + 86400)["retry_ts"] is None


# ---------- how long, and when ----------
def test_hours_from_half_full_match_the_measured_rig():
    # 940 W into the battery while the home's 460 W passes through a 1,400 W outlet.
    stored = fc.stored_charge_w(1000, 0.863, bypass=True, supply_limit_w=1400, home_w=460)
    assert stored == pytest.approx(940 * 0.863)
    hours = fc.hours_needed(50, 30240, stored, allowance_h=0)
    assert 18 <= hours <= 19.5                         # "about 18 h" measured
    assert fc.hours_needed(50, 30240, stored, allowance_h=3) == pytest.approx(hours + 3)


def test_charging_power_without_bypass_carries_the_home():
    assert fc.stored_charge_w(1000, 0.9, bypass=False, supply_limit_w=None, home_w=400) == pytest.approx(540)
    assert fc.stored_charge_w(300, 0.9, bypass=False, supply_limit_w=None, home_w=400) == 0
    assert fc.hours_needed(50, 30240, 0, 3) is None


SUNRISE = at("2026-12-05T07:05:00-08:00")


def test_start_so_the_run_ends_at_sunrise():
    now = at("2026-12-04T18:00:00-08:00")
    assert fc.grid_start_ts(now, SUNRISE, 5.0) == SUNRISE - 5 * 3600


def test_start_now_when_the_ideal_start_has_passed():
    now = at("2026-12-05T03:00:00-08:00")
    assert fc.grid_start_ts(now, SUNRISE, 5.0) == now


def test_a_run_longer_than_the_night_starts_now_and_carries_past_sunrise():
    now = at("2026-12-04T18:00:00-08:00")
    start = fc.grid_start_ts(now, SUNRISE, 20.0)
    assert start == now and start + 20 * 3600 > SUNRISE


def test_run_limit_is_one_and_a_half_estimates_capped_at_36_hours():
    assert fc.run_limit_s(4) == 6 * 3600
    assert fc.run_limit_s(30) == 36 * 3600
    assert fc.run_limit_s(None) == 36 * 3600


def test_top_off_allowance_measured_on_a_grid_full_charge():
    full_ts = T0 + 6 * 3600
    rows = [{"ts": T0 + i * 60, "soc": 94 if i == 0 else 95 + 5 * i / 360, "ac_input_w": 900, "solar_w": 0}
            for i in range(360)]
    # 95 -> 100 % of 30,240 Wh at 800 W stored is 1.89 h; it took 6 h.
    allowance = fc.top_off_allowance_h(rows, full_ts=full_ts, capacity_wh=30240, stored_w=800)
    assert allowance == pytest.approx(6 - 0.05 * 30240 / 800 - 1 / 60, abs=0.02)
    sunny = [{**row, "solar_w": 600} for row in rows]
    assert fc.top_off_allowance_h(sunny, full_ts=full_ts, capacity_wh=30240, stored_w=800) is None
    assert fc.top_off_allowance_h(rows[100:], full_ts=full_ts, capacity_wh=30240, stored_w=800) is None


# ---------- the decision ----------
EVENING = at("2026-12-04T18:00:00-08:00")
LAST_FULL = at("2026-10-16T15:29:00-07:00")


def decide(**over):
    kwargs = {
        "now": EVENING, "tz": LA, "enabled": True, "every_months": 1, "last_full_ts": LAST_FULL,
        "failed_ts": None, "run": None, "soc_pct": 85.0, "capacity_wh": 30240,
        "stored_w": 811.0, "allowance_h": 3.0, "sunrise_ts": SUNRISE, "solar_ts": None,
        "ceiling_pct": None, "grid_available": True,
    }
    return fc.decide(**{**kwargs, **over})


def test_everything_is_off_when_the_setting_is_off():
    out = decide(enabled=False, run={"started_ts": EVENING - 3600, "estimate_h": 8})
    assert out["state"] == "idle" and out["due"] is False
    assert out["action"] is None and out["run"] is None
    assert fc.holds_car(out) is False


def test_not_due_leaves_the_plan_alone():
    out = decide(every_months=3)
    assert out["state"] == "idle" and out["action"] is None and not fc.holds_car(out)


def test_solar_first_waits_for_the_sun_when_the_forecast_gets_there():
    sun = at("2026-12-05T13:00:00-08:00")
    out = decide(solar_ts=sun)
    assert out["state"] == "waiting_for_sun" and out["action"] is None
    assert out["reason"] == "full charge due: waiting for the sun on Saturday"
    assert fc.holds_car(out)


def test_solar_full_ts_looks_36_hours_ahead():
    now = EVENING
    hours = [{"ts": now + h * 3600, "predicted_soc": 60 + h} for h in range(1, 50)]
    assert fc.solar_full_ts(hours, now) is None                     # reaches 100 at 40 h
    hours[30]["predicted_soc"] = 100.0
    assert fc.solar_full_ts(hours, now) == now + 31 * 3600
    assert fc.solar_full_ts([{"ts": now + 3600, "predicted_soc": 99.9}], now) is None


def test_grid_run_is_scheduled_to_end_at_sunrise():
    out = decide()
    hours = (100 - 85) / 100 * 30240 / 811 + 3
    assert out["state"] == "scheduled" and out["action"] is None
    assert out["estimate_h"] == pytest.approx(hours, abs=0.01)
    assert out["starts_ts"] == pytest.approx(SUNRISE - out["estimate_h"] * 3600)
    assert out["reason"].startswith("full charge due: charging to 100% from ")
    assert fc.holds_car(out)


def test_grid_run_starts_now_and_records_the_run_when_the_start_has_come():
    now = SUNRISE - 3600
    out = decide(now=now)
    assert out["state"] == "charging" and out["action"] == "on" and out["event"] == "started"
    assert out["run"] == {"started_ts": now, "estimate_h": out["estimate_h"], "start_soc_pct": 85.0}


def test_a_charge_already_running_becomes_the_full_charge_at_once():
    out = decide(planner_on=True)
    assert out["action"] == "on" and out["starts_ts"] == EVENING


def test_a_new_run_waits_out_an_hour_after_the_plug_went_off():
    now = SUNRISE - 3600
    out = decide(now=now, pause_until=now + 1500)
    assert out["state"] == "scheduled" and out["starts_ts"] == now + 1500 and out["action"] is None


def test_a_running_charge_stays_one_run_whatever_else_happens():
    run = {"started_ts": EVENING - 2 * 3600, "estimate_h": 8.0}
    # The sun would now finish it, the planner would stop and sunrise is past:
    # the run carries on to full.
    out = decide(run=run, solar_ts=EVENING + 3600, sunrise_ts=EVENING - 600, soc_pct=97)
    assert out["state"] == "charging" and out["action"] == "on" and out["event"] is None
    assert out["run"] is run and out["starts_ts"] == run["started_ts"]


def test_a_hold_pauses_the_run_without_ending_it():
    run = {"started_ts": EVENING - 3600, "estimate_h": 8.0}
    out = decide(run=run, hold=True)
    assert out["state"] == "charging" and out["action"] == "off" and out["run"] is run
    assert decide(run=run)["action"] == "on"


@pytest.mark.parametrize(("elapsed_h", "estimate_h", "stops"), [
    (11.9, 8.0, False), (12.0, 8.0, True),      # 1.5x the estimate
    (35.9, 30.0, False), (36.0, 30.0, True),    # 36 hours
])
def test_safety_bound_stops_a_run_that_cannot_reach_full(elapsed_h, estimate_h, stops):
    run = {"started_ts": EVENING - elapsed_h * 3600, "estimate_h": estimate_h}
    out = decide(run=run)
    if stops:
        assert out["state"] == "could_not_finish" and out["action"] == "off" and out["event"] == "failed"
        assert out["run"] is None and out["due"] is False and out["due_ts"] == EVENING + fc.RETRY_AFTER_S
        assert out["reason"].startswith("full charge stopped: could not reach 100% in ")
        assert not fc.holds_car(out)
    else:
        assert out["action"] == "on"


def test_after_a_failure_it_waits_then_tries_again():
    failed = EVENING - 3 * 86400
    waiting = decide(failed_ts=failed)
    assert waiting["state"] == "could_not_finish" and waiting["action"] is None
    assert not fc.holds_car(waiting)
    again = decide(failed_ts=failed, now=failed + fc.RETRY_AFTER_S, sunrise_ts=failed + fc.RETRY_AFTER_S + 3600)
    assert again["state"] == "charging" and again["action"] == "on"


def test_a_learned_ceiling_below_100_means_it_is_not_started():
    out = decide(ceiling_pct=92.0, now=SUNRISE - 600)
    assert out["state"] == "could_not_finish" and out["action"] is None and out["run"] is None
    assert "92%" in out["reason"]
    assert not fc.holds_car(out)
    assert decide(ceiling_pct=None, now=SUNRISE - 600)["action"] == "on"


def test_without_grid_charging_only_the_sun_can_do_it():
    out = decide(grid_available=False)
    assert out["state"] == "waiting_for_sun" and out["action"] is None and fc.holds_car(out)


def test_standing_reuses_the_planned_state_for_the_same_due_date():
    planned = decide(solar_ts=at("2026-12-05T13:00:00-08:00"))
    kwargs = {"now": EVENING + 60, "tz": LA, "enabled": True, "every_months": 1,
              "last_full_ts": LAST_FULL, "failed_ts": None, "run": None, "grid_available": True}
    assert fc.standing(**kwargs, planned=planned)["state"] == "waiting_for_sun"
    assert fc.standing(**kwargs, planned=None)["state"] == "scheduled"
    running = fc.standing(**{**kwargs, "run": {"started_ts": EVENING, "estimate_h": 6}}, planned=planned)
    assert running["state"] == "charging" and fc.holds_car(running)
    newer = fc.standing(**{**kwargs, "last_full_ts": EVENING - 60}, planned=planned)
    assert newer["state"] == "idle" and not fc.holds_car(newer)


def test_state_file_round_trip(isolated_data):
    fc.save_state("MAIN", {"run": {"started_ts": 10.0, "estimate_h": 5}, "failed_ts": None,
                           "failed_reason": None, "ended_ts": None, "completed_ts": 3.0, "due_since": None})
    loaded = fc.load_state("MAIN")
    assert loaded["run"] == {"started_ts": 10.0, "estimate_h": 5} and loaded["completed_ts"] == 3.0
    assert fc.load_state("OTHER")["run"] is None
    (isolated_data / "full_charge_state.json").write_text("not json")
    assert fc.load_state("MAIN")["run"] is None


def test_state_updates_do_not_undo_a_run_started_meanwhile(isolated_data):
    fc.update_state("MAIN", {"run": {"started_ts": 10.0, "estimate_h": 5}})
    # A page read the old run (started at 10) and decided it was finished,
    # while the planner had already started a new one at 20.
    fc.update_state("MAIN", {"run": {"started_ts": 20.0, "estimate_h": 5}})
    kept = fc.update_state("MAIN", {"run": None, "ended_ts": 30.0, "due_since": None}, clear_run_started=10.0)
    assert kept["run"]["started_ts"] == 20.0 and kept["ended_ts"] is None
    cleared = fc.update_state("MAIN", {"run": None, "ended_ts": 40.0}, clear_run_started=20.0)
    assert cleared["run"] is None and cleared["ended_ts"] == 40.0
    fc.update_state("MAIN", {"due_since": 50.0})
    assert fc.load_state("MAIN")["ended_ts"] == 40.0 and fc.load_state("MAIN")["due_since"] == 50.0
