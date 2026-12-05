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


def test_a_pack_seen_in_the_last_day_needs_a_fresh_reading():
    # PACK-4 last spoke 40 minutes earlier (at 85%); the four that reported
    # around the moment all read 100: nothing says PACK-4 is full.
    rows = minutes(T0, 1)
    packs = pack_rows(T0 - 2400, [85] * 5) + pack_rows(T0 + 60, [100] * 4, PACKS[:4])
    assert fc.full_moments(rows, packs) == []


def test_a_pack_last_seen_over_a_day_ago_is_left_out():
    rows = minutes(T0, 1)
    packs = pack_rows(T0 - 25 * 3600, [85] * 5) + pack_rows(T0 + 60, [100] * 4, PACKS[:4])
    assert fc.full_moments(rows, packs) == [T0]


def test_a_gap_in_pack_data_never_leaves_main_alone_full():
    # 2026-12-03: main at 100 (99 there), the packs at 78-89; then pack data
    # stops for hours. Main alone must not become "full" an hour later.
    rows = minutes(T0, 180)
    packs = pack_rows(T0, [78, 89, 99, 85, 80]) + pack_rows(T0 + 900, [78, 89, 99, 85, 80])
    assert fc.full_moments(rows, packs) == []
    # Days later, still no pack data: the device had packs this week.
    assert fc.full_moments(minutes(T0 + 6 * 86400, 3), packs) == []
    # A week and more without a word from any pack: main alone decides.
    assert fc.full_moments(minutes(T0 + 8 * 86400, 2), packs) == [T0 + 8 * 86400, T0 + 8 * 86400 + 60]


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


def _bms(count, *, main=99, ac_w=20, pack=99, grid=True, gap_at=None, drew=True):
    # The minute before: the charger taking real power (it was charging).
    rows = [(T0 - 60, main, 900)] if drew else []
    rows += [(T0 + i * 60, main, ac_w) for i in range(count) if i != gap_at]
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
    {"drew": False},                    # the charger never took power (slow to start)
])
def test_bms_finished_needs_every_condition(kwargs):
    count = 25 if "gap_at" not in kwargs else 35
    found = _bms(count, **kwargs)
    if "gap_at" in kwargs:
        assert found and found[0] == T0 + (10 + 20) * 60    # 20 minutes counted from after the gap
    else:
        assert found == []


def test_grid_charging_is_on_only_while_the_planner_keeps_commanding_it():
    # ON every five minutes for an hour, then nothing (the ticks stopped, or
    # the laundry interlock switched the plug off without a decision row).
    commands = [(T0 + i * 300, "on") for i in range(13)]
    assert fc.grid_on_spans(commands) == [(T0, T0 + 3600 + fc.GRID_ON_FRESH_S)]
    # An OFF decision ends it at once, executed or not; a later ON starts anew.
    commands += [(T0 + 3900, "off"), (T0 + 4200, "off"), (T0 + 7200, "on")]
    assert fc.grid_on_spans(commands) == [(T0, T0 + 3900), (T0 + 7200, T0 + 7200 + fc.GRID_ON_FRESH_S)]
    assert fc.grid_on_spans([(T0, "on"), (T0 + 120, "off")]) == [(T0, T0 + 120)]
    assert fc.grid_on_spans([(T0, "off")]) == []


def test_bms_finished_does_not_fire_once_the_plug_stopped_being_commanded_on():
    rows = [(T0 - 60, 99, 900)] + [(T0 + i * 60, 99, 0) for i in range(40)]
    packs = [r for i in range(0, 45, 5) for r in pack_rows(T0 + i * 60, [99] * 5)]
    spans = fc.grid_on_spans([(T0 - 300, "on")])          # one ON, then silence
    assert fc.full_moments(rows, packs, spans) == []
    spans = fc.grid_on_spans([(T0 + i * 300 - 300, "on") for i in range(9)])
    assert fc.full_moments(rows, packs, spans)[0] == T0 + 19 * 60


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


def test_run_limit_is_one_and_a_half_estimates_with_room_for_the_top_capped_at_36_hours():
    assert fc.run_limit_s(20.0) == 30 * 3600                  # 1.5x
    assert fc.run_limit_s(3.4) == pytest.approx((3.4 + 8) * 3600)   # from 97%: 6 h tops fit
    assert fc.run_limit_s(30.0) == 36 * 3600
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


def test_solar_first_wants_the_forecast_to_stay_full_long_enough_for_the_top():
    # The forecaster climbs straight to 100%; the BMS takes hours more. A day
    # whose forecast touches 100 for an hour before sunset is not enough.
    now = EVENING
    touch = [{"ts": now + h * 3600, "predicted_soc": 100.0 if h == 18 else 90.0} for h in range(1, 37)]
    assert fc.solar_full_ts(touch, now) == now + 18 * 3600
    assert fc.solar_full_ts(touch, now, hold_s=3 * 3600) is None
    held = [{"ts": now + h * 3600, "predicted_soc": 100.0 if 17 <= h <= 20 else 90.0} for h in range(1, 37)]
    assert fc.solar_full_ts(held, now, hold_s=3 * 3600) == now + 17 * 3600


def test_after_one_missed_sun_day_the_grid_does_it():
    sun = at("2026-12-05T13:00:00-08:00")
    assert not fc.sun_missed(None, sun + 86400, 3.0)
    assert not fc.sun_missed(sun, sun + 3 * 3600, 3.0)
    assert fc.sun_missed(sun, sun + 3 * 3600 + 1, 3.0)
    out = decide(solar_ts=sun + 86400, sun_was_missed=True)
    assert out["state"] == "scheduled" and out["sun_ts"] is None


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


def test_the_start_counts_the_drain_while_it_waits():
    # Waiting, the home drains about 860 W, as fast as charging stores
    # (811 W): each hour of waiting adds about an hour to the run. The
    # start is where the run from the SOC then ends at sunrise.
    drain = 860 / 30240 * 100
    hours = [{"ts": EVENING + h * 3600, "predicted_soc": 85 - drain * h} for h in range(1, 20)]
    out = decide(forecast_hours=hours)
    naive = decide()
    assert out["state"] == "scheduled" and out["starts_ts"] < naive["starts_ts"] - 3600
    soc_then = 85 - drain * (out["starts_ts"] - EVENING) / 3600
    needed = (100 - soc_then) / 100 * 30240 / 811 + 3
    assert out["estimate_h"] == pytest.approx(needed, abs=0.01)
    assert out["starts_ts"] + needed * 3600 == pytest.approx(SUNRISE, abs=60)
    # When that start comes, the run it then works out still ends at sunrise.
    later = decide(now=out["starts_ts"] + 1, soc_pct=soc_then,
                   forecast_hours=[h for h in hours if h["ts"] > out["starts_ts"]])
    assert later["action"] == "on" and later["estimate_h"] == pytest.approx(needed, abs=0.05)


def test_planned_start_is_now_once_the_run_no_longer_fits():
    def hours_for(soc):
        return (100 - soc) / 100 * 30240 / 811 + 3

    start, needed = fc.planned_start(now=EVENING, sunrise_ts=EVENING + 3600, soc_pct=85, hours_for=hours_for)
    assert start == EVENING and needed == pytest.approx(hours_for(85))
    start, needed = fc.planned_start(now=EVENING, sunrise_ts=None, soc_pct=85, hours_for=hours_for)
    assert start == EVENING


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
    assert out["state"] == "charging" and out["action"] == "off"
    # The hours still needed when the hold began are kept (see the bound).
    need = fc.hours_needed(85.0, 30240, 811.0, 3.0)
    assert out["run"] == {**run, "held_since": EVENING, "held_need_h": round(need, 3)}
    assert decide(run=run)["action"] == "on"
    # Recorded once per hold: later ticks of the same hold keep it.
    later = decide(run=out["run"], hold=True, now=EVENING + 3600, soc_pct=80.0)
    assert later["run"]["held_need_h"] == round(need, 3)


def test_time_on_hold_does_not_count_toward_the_safety_bound():
    # 37 h since the start, 3 h of it on a laundry or manual hold: 34 h of
    # charging, under the 36 h bound.
    run = {"started_ts": EVENING - 37 * 3600, "estimate_h": 30.0, "held_s": 3 * 3600.0}
    assert decide(run=run)["action"] == "on"
    assert decide(run={**run, "held_s": 0.0})["event"] == "failed"
    # A hold in progress counts too, and ending it books its time.
    on_hold = {"started_ts": EVENING - 37 * 3600, "estimate_h": 30.0, "held_since": EVENING - 2 * 3600,
               "held_s": 3600.0}
    out = decide(run=on_hold, hold=True)
    assert out["action"] == "off" and out["event"] is None
    assert out["run"] == {**on_hold, "held_need_h": round(fc.hours_needed(85.0, 30240, 811.0, 3.0), 3)}
    resumed = decide(run=on_hold)
    assert resumed["action"] == "on" and resumed["run"]["held_s"] == 3 * 3600.0
    assert resumed["run"]["held_since"] is None


def test_a_new_run_does_not_start_during_a_hold():
    out = decide(now=SUNRISE - 3600, hold=True)
    assert out["state"] == "scheduled" and out["action"] is None and out["run"] is None
    assert out["reason"].endswith("waiting for the hold to end")


@pytest.mark.parametrize(("elapsed_h", "estimate_h", "stops"), [
    (23.9, 16.0, False), (24.0, 16.0, True),    # 1.5x the estimate
    (11.3, 3.4, False), (11.4, 3.4, True),      # at least 8 h more than it
    (35.9, 30.0, False), (36.0, 30.0, True),    # 36 hours
])
def test_safety_bound_stops_a_run_that_cannot_reach_full(elapsed_h, estimate_h, stops):
    run = {"started_ts": EVENING - elapsed_h * 3600, "estimate_h": estimate_h}
    out = decide(run=run)
    if stops:
        assert out["state"] == "could_not_finish" and out["action"] == "off" and out["event"] == "failed"
        assert out["due"] is False and out["due_ts"] == EVENING + fc.RETRY_AFTER_S
        assert out["reason"].startswith("full charge stopped: could not reach 100% in ")
        # The run stays, with the reason, until its OFF is confirmed; the
        # car waits for that (the battery near full takes ~0 W, so the
        # car's own "grid charging" yield would not fire).
        assert out["run"] == {**run, "failed_ts": EVENING, "failed_reason": out["reason"]}
        assert out["stopping"] is True and fc.holds_car(out)
    else:
        assert out["action"] == "on"


def test_after_a_failure_it_waits_then_tries_again():
    failed = EVENING - 3 * 86400
    waiting = decide(failed_ts=failed)
    assert waiting["state"] == "could_not_finish" and waiting["action"] is None
    assert not fc.holds_car(waiting)
    again = decide(failed_ts=failed, now=failed + fc.RETRY_AFTER_S, sunrise_ts=failed + fc.RETRY_AFTER_S + 3600)
    assert again["state"] == "charging" and again["action"] == "on"


def test_a_learned_ceiling_below_100_sends_it_to_the_grid():
    # An imbalance is what teaches the forecaster a low ceiling; balancing
    # is the cure, so the grid run goes ahead and the sun is not waited for.
    out = decide(ceiling_pct=92.0, now=SUNRISE - 600)
    assert out["state"] == "charging" and out["action"] == "on" and out["event"] == "started"
    sunny = decide(ceiling_pct=78.0, solar_ts=at("2026-12-05T13:00:00-08:00"))
    assert sunny["state"] == "scheduled" and sunny["sun_ts"] is None
    assert "topping out at 78%" in sunny["reason"] and fc.holds_car(sunny)


def test_without_grid_charging_only_the_sun_can_do_it():
    out = decide(grid_available=False)
    assert out["state"] == "waiting_for_sun" and out["action"] is None and fc.holds_car(out)


def test_without_a_grid_run_the_car_is_held_for_a_week_of_each_due_period():
    due_since = EVENING - 2 * 86400
    ends = fc.no_grid_hold_ends_ts(due_since, EVENING, 1, 7, LA)
    assert ends == due_since + 7 * 86400
    held = decide(grid_available=False, car_hold_ends_ts=ends)
    assert fc.holds_car(held) and held["car_released"] is False
    released = decide(grid_available=False, car_hold_ends_ts=ends, now=ends)
    assert released["car_released"] is True and not fc.holds_car(released)
    assert released["reason"] == "full charge due: grid charging is off, so the car is charging again"
    sun = decide(grid_available=False, car_hold_ends_ts=ends, now=ends,
                 solar_ts=at("2026-12-12T13:00:00-08:00"))
    assert not fc.holds_car(sun)
    # The next due period (a month on, still not full) holds it again.
    next_period = fc.add_months(due_since, 1, LA)
    assert fc.no_grid_hold_ends_ts(due_since, next_period + 60, 1, 7, LA) == next_period + 7 * 86400
    assert fc.no_grid_hold_ends_ts(None, EVENING, 1, 7, LA) is None


def test_a_run_that_reached_full_switches_off_and_holds_the_car_until_the_plug_is_off():
    run = {"started_ts": EVENING - 10 * 3600, "estimate_h": 12.0}
    out = decide(run=run, last_full_ts=EVENING - 60)
    assert out["action"] == "off" and out["event"] == "completed" and out["run"] is run
    assert out["stopping"] is True and out["due"] is False and fc.holds_car(out)
    status = fc.standing(now=EVENING, tz=LA, enabled=True, every_months=1, last_full_ts=EVENING - 60,
                         failed_ts=None, run=run, planned=None, grid_available=True)
    assert status["state"] == "idle" and status["stopping"] is True and fc.holds_car(status)
    cleared = fc.standing(now=EVENING, tz=LA, enabled=True, every_months=1, last_full_ts=EVENING - 60,
                          failed_ts=None, run=None, planned=None, grid_available=True)
    assert not fc.holds_car(cleared)


def test_standing_ignores_a_plan_that_is_no_longer_current():
    planned = {**decide(), "planned_at": EVENING}
    kwargs = {"tz": LA, "enabled": True, "every_months": 1, "last_full_ts": LAST_FULL,
              "failed_ts": None, "run": None, "grid_available": True}
    fresh = fc.standing(now=EVENING + 600, planned=planned, **kwargs)
    assert fresh["starts_ts"] == planned["starts_ts"]
    stale = fc.standing(now=EVENING + fc.PLAN_FRESH_S + 1, planned=planned, **kwargs)
    assert stale["state"] == "scheduled" and stale["starts_ts"] is None
    assert stale["reason"] == "full charge due: the start time is worked out at the next plan check"


def test_standing_reuses_the_planned_state_for_the_same_due_date():
    planned = {**decide(solar_ts=at("2026-12-05T13:00:00-08:00")), "planned_at": EVENING}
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


def test_a_hold_recorded_in_a_run_only_applies_to_that_run(isolated_data):
    fc.update_state("MAIN", {"run": {"started_ts": 20.0, "estimate_h": 5}})
    kept = fc.update_state("MAIN", {"run": {"started_ts": 10.0, "estimate_h": 5, "held_since": 30.0}},
                           clear_run_started=10.0)
    assert kept["run"] == {"started_ts": 20.0, "estimate_h": 5}
    fc.update_state("MAIN", {"run": None})
    assert fc.update_state("MAIN", {"run": {"started_ts": 20.0, "held_since": 30.0}},
                           clear_run_started=20.0)["run"] is None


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


# ---------- a run that gives up, a hold, quiet packs, test mode (sim and review, round 2) ----------
def test_a_run_that_gives_up_while_the_planner_wants_to_charge_hands_it_the_plug():
    # Switching off and letting the planner switch on again minutes later is
    # a short pause; the plug stays on as one run under the planner.
    run = {"started_ts": EVENING - 24 * 3600, "estimate_h": 16.0}
    out = decide(run=run, planner_wants=True)
    assert out["event"] == "handed_over" and out["action"] is None
    reason = out["run"]["failed_reason"]
    assert reason.startswith("full charge stopped: could not reach 100% in 24 h of charging")
    assert out["run"] == {**run, "failed_ts": EVENING, "failed_reason": reason, "handed_over_ts": EVENING}
    assert out["reason"] == reason + "; grid charging carries on as planned"
    assert out["stopping"] is True and fc.holds_car(out)
    # Later ticks leave the plug to the planner; the car waits for its OFF.
    later = decide(run=out["run"], now=EVENING + 300, failed_ts=EVENING)
    assert later["action"] is None and later["event"] is None and later["run"] == out["run"]
    assert later["state"] == "could_not_finish" and fc.holds_car(later)
    # With the planner not wanting the plug the run switches it off, and
    # sends the OFF again until it is confirmed.
    alone = decide(run=run)
    assert alone["event"] == "failed" and alone["action"] == "off"
    again = decide(run=alone["run"], now=EVENING + 300)
    assert again["event"] == "failed" and again["action"] == "off" and again["run"] == alone["run"]
    assert again["due_ts"] == EVENING + fc.RETRY_AFTER_S and again["reason"] == alone["reason"]


def test_a_run_that_gave_up_holds_the_car_until_its_off_is_confirmed():
    run = {"started_ts": EVENING - 30 * 3600, "estimate_h": 16.0, "failed_ts": EVENING - 300,
           "failed_reason": "full charge stopped: could not reach 100% in 24 h of charging; trying again on Dec 11"}
    kwargs = {"now": EVENING, "tz": LA, "enabled": True, "every_months": 1, "last_full_ts": LAST_FULL,
              "planned": None, "grid_available": True}
    status = fc.standing(failed_ts=None, run=run, **kwargs)
    assert status["stopping"] is True and status["state"] == "could_not_finish" and fc.holds_car(status)
    assert status["due"] is False and status["due_ts"] == EVENING - 300 + fc.RETRY_AFTER_S
    assert status["reason"] == run["failed_reason"]
    done = fc.standing(failed_ts=EVENING - 300, run=None, **kwargs)
    assert done["state"] == "could_not_finish" and not fc.holds_car(done)


def test_after_a_hold_the_bound_grows_by_what_the_hold_drained():
    # A two-day manual hold 6 h into a 19 h run empties the battery (70% ->
    # 5%): the bound from the start's estimate (28.5 h of charging) would
    # end the run as "could not reach 100%" long before it could get there.
    # It grows by 1.5x the hours the drain added, past 36 h if it must.
    need_then = fc.hours_needed(70.0, 30240, 811.0, 3.0)
    run = {"started_ts": EVENING - 54 * 3600, "estimate_h": 19.0, "held_since": EVENING - 48 * 3600,
           "held_s": 0.0, "held_need_h": round(need_then, 3)}
    resumed = decide(run=run, soc_pct=5.0)
    need = fc.hours_needed(5.0, 30240, 811.0, 3.0)
    assert resumed["action"] == "on" and resumed["run"]["need_after_hold_h"] == pytest.approx(need, abs=0.01)
    bound = fc.run_limit_s(19.0) + (need - need_then) * 1.5 * 3600
    assert bound > fc.MAX_RUN_S
    assert resumed["run"]["bound_s"] == pytest.approx(bound, abs=2)
    assert "held_need_h" not in resumed["run"] and resumed["run"]["resumed_ts"] == EVENING
    assert decide(run=resumed["run"], now=EVENING + 25 * 3600)["action"] == "on"       # 31 h charged
    # The grown bound still ends a run that cannot get there.
    assert decide(run=resumed["run"], now=EVENING + bound - 6 * 3600 + 60)["event"] == "failed"
    # A hold that drained nothing adds nothing.
    short = {"started_ts": EVENING - 10 * 3600, "estimate_h": 19.0, "held_since": EVENING - 1800,
             "held_need_h": round(fc.hours_needed(95.0, 30240, 811.0, 3.0), 3)}
    assert fc.run_bound_s(decide(run=short, soc_pct=95.0)["run"]) == pytest.approx(fc.run_limit_s(19.0), abs=2)


def test_a_hold_in_which_the_sun_charged_the_battery_does_not_shrink_the_bound():
    # A three-hour hold in daylight: the sun took the battery from 80% to
    # 90% meanwhile, so the run needs less than when the hold began. The
    # bound stays where it was; it never shrinks.
    run = {"started_ts": EVENING - 10 * 3600, "estimate_h": 19.0, "held_since": EVENING - 3 * 3600,
           "held_s": 0.0, "held_need_h": round(fc.hours_needed(80.0, 30240, 811.0, 3.0), 3)}
    resumed = decide(run=run, soc_pct=90.0)
    assert resumed["action"] == "on"
    assert fc.run_bound_s(resumed["run"]) == pytest.approx(fc.run_limit_s(19.0), abs=2)


def test_a_second_hold_keeps_what_the_first_one_added_to_the_bound():
    # A two-day manual hold drained the battery (70% -> 5%) and grew the
    # bound; a laundry hold later drains nothing. The bound keeps the growth
    # of the first hold.
    run = {"started_ts": EVENING - 50 * 3600, "estimate_h": 19.0, "held_since": EVENING - 48 * 3600,
           "held_s": 0.0, "held_need_h": round(fc.hours_needed(70.0, 30240, 811.0, 3.0), 3)}
    first = decide(run=run, soc_pct=5.0)["run"]
    grown = fc.run_bound_s(first)
    assert grown > fc.run_limit_s(19.0) + 3600
    held = decide(run=first, now=EVENING + 3600, soc_pct=20.0, hold=True)["run"]
    again = decide(run=held, now=EVENING + 3600 + 2400, soc_pct=20.0)
    assert again["action"] == "on" and again["run"]["held_since"] is None
    assert fc.run_bound_s(again["run"]) == pytest.approx(grown, abs=2)


def test_holds_that_keep_coming_do_not_keep_a_stuck_run_going():
    # One pack never gets past 98%: the battery stays at 98% whatever the
    # charge. A 40-minute laundry hold every 8 h of charging drains nothing
    # (the SOC reads the same after it), so the run still gives up at the
    # bound its estimate gave, not 8 h later at every hold.
    start = EVENING
    run = decide(now=start, sunrise_ts=start - 600, soc_pct=98.0)["run"]
    bound = fc.run_bound_s(run)
    now, out = start, None
    for _ in range(12):
        for _hour in range(8):
            now += 3600
            out = decide(run=run, now=now, soc_pct=98.0)
            if out["event"] == "failed":
                break
            run = out["run"]
        if out["event"] == "failed":
            break
        run = decide(run=run, now=now + 300, soc_pct=98.0, hold=True)["run"]
        now += 2700
        run = decide(run=run, now=now, soc_pct=98.0)["run"]
    assert out["event"] == "failed"
    assert fc.run_charging_s(out["run"], now) <= bound + 3600


def test_charger_idle_needs_real_power_first_then_quiet_minutes():
    rows = [(T0 + i * 60, 99, 900) for i in range(10)] + [(T0 + (10 + i) * 60, 100, 0) for i in range(25)]
    assert fc.charger_idle_since(rows, T0) == T0 + 600
    assert fc.charger_idle_since(rows[10:], T0) is None                    # never took power
    assert fc.charger_idle_since(rows, T0 + 700) is None                   # power before the run counts not
    assert fc.charger_idle_since([*rows, (T0 + 35 * 60, 100, 300)], T0) is None   # taking charge again
    assert fc.charger_idle_since([*rows[:20], *rows[22:]], T0) == T0 + 22 * 60   # a gap restarts it
    assert fc.charger_idle_since([(T0, 98, 0), *rows[10:]], T0 - 60) is None


def test_a_run_whose_packs_went_quiet_stops_once_the_battery_stops_taking_charge():
    run = {"started_ts": EVENING - 6 * 3600, "estimate_h": 8.0}
    quiet = EVENING - 5 * 3600                     # 1 PM
    assert decide(run=run, packs_quiet_since=quiet)["action"] == "on"
    assert decide(run=run, packs_quiet_since=quiet, charger_idle_since=EVENING - 600)["action"] == "on"
    out = decide(run=run, packs_quiet_since=quiet, charger_idle_since=EVENING - 1200)
    assert out["event"] == "failed" and out["action"] == "off" and out["stopping"] is True
    assert out["reason"] == ("full charge stopped: the battery stopped taking charge, but the packs have not "
                             "reported since 1 PM, so 100% could not be confirmed; trying again on Dec 11")
    # Idle from before the run resumed after a hold does not count.
    resumed = {**run, "resumed_ts": EVENING - 600}
    assert decide(run=resumed, packs_quiet_since=quiet, charger_idle_since=EVENING - 1200)["action"] == "on"
    # Reaching the bound with the packs quiet says that, not "could not reach 100%".
    long = {"started_ts": EVENING - 17 * 3600, "estimate_h": 8.0}
    bound = decide(run=long, packs_quiet_since=quiet)
    assert bound["event"] == "failed" and "could not reach 100% in" not in bound["reason"]
    assert bound["reason"].startswith("full charge stopped: the packs have not reported since 1 PM, so 100% "
                                      "could not be confirmed in 17 h of charging")


def test_a_manual_hold_left_on_releases_the_car_after_its_week_and_shows_the_run_paused():
    run = {"started_ts": EVENING - 3600, "estimate_h": 8.0, "held_since": EVENING - 1800}
    held = decide(run=run, hold=True, car_hold_ends_ts=EVENING + 60)
    assert held["paused"] is True and held["state"] == "charging" and fc.holds_car(held)
    assert held["reason"] == fc.PAUSED_REASON
    released = decide(run=run, hold=True, car_hold_ends_ts=EVENING - 60)
    assert released["car_released"] is True and not fc.holds_car(released)
    assert released["reason"] == "full charge due: grid charging is on hold, so the car is charging again"
    waiting = decide(now=SUNRISE - 3600, hold=True, car_hold_ends_ts=SUNRISE - 7200)
    assert waiting["state"] == "scheduled" and waiting["car_released"] is True and not fc.holds_car(waiting)
    status = fc.standing(now=EVENING, tz=LA, enabled=True, every_months=1, last_full_ts=LAST_FULL,
                         failed_ts=None, run=run, planned=None, grid_available=True,
                         car_hold_ends_ts=EVENING - 60)
    assert status["paused"] is True and status["car_released"] is True and not fc.holds_car(status)


def test_test_mode_works_out_the_run_and_does_nothing():
    out = decide(dry_run=True, grid_available=False, now=SUNRISE - 600)
    assert out["state"] == "scheduled" and out["dry_run"] is True
    assert out["action"] is None and out["run"] is None and out["event"] is None
    assert out["reason"].startswith("full charge due: would charge to 100% from 6:55 AM, about 8.6 h")
    assert out["reason"].endswith("(test mode: nothing is switched)") and not fc.holds_car(out)
    sun = decide(dry_run=True, grid_available=False, solar_ts=at("2026-12-05T13:00:00-08:00"))
    assert sun["state"] == "waiting_for_sun" and sun["dry_run"] is True and not fc.holds_car(sun)
    status = fc.standing(now=EVENING, tz=LA, enabled=True, every_months=1, last_full_ts=LAST_FULL,
                         failed_ts=None, run=None, planned=None, grid_available=False, dry_run=True)
    assert status["dry_run"] is True and not fc.holds_car(status)


def test_grid_charging_goes_stale_between_on_commands_too_far_apart():
    gap = fc.GRID_ON_FRESH_S + 60
    assert fc.grid_on_spans([(T0, "on"), (T0 + gap, "on")]) == [
        (T0, T0 + fc.GRID_ON_FRESH_S), (T0 + gap, T0 + gap + fc.GRID_ON_FRESH_S)]


def test_a_change_worked_out_under_the_lock_sees_what_was_written_since(isolated_data):
    stale = fc.load_state("MAIN")
    fc.update_state("MAIN", {"due_since": 10.0, "sun_wait_ts": 20.0})
    assert stale["due_since"] is None
    fc.update_state("MAIN", mutate=lambda entry: {} if entry["due_since"] is not None
                    else {"due_since": 30.0, "sun_wait_ts": None})
    assert fc.load_state("MAIN")["sun_wait_ts"] == 20.0 and fc.load_state("MAIN")["due_since"] == 10.0


def test_waiting_after_the_packs_went_quiet_says_so_not_could_not_reach_100():
    failed = EVENING - 86400
    quiet = ("full charge stopped: the battery stopped taking charge, but the packs have not reported since "
             "1 PM, so 100% could not be confirmed; trying again on Dec 10")
    out = decide(failed_ts=failed, failed_reason=quiet)
    assert out["reason"] == "full charge could not confirm 100% (pack readings missing); trying again on Dec 10"
    assert decide(failed_ts=failed)["reason"] == "full charge could not reach 100%; trying again on Dec 10"
    status = fc.standing(now=EVENING, tz=LA, enabled=True, every_months=1, last_full_ts=LAST_FULL,
                         failed_ts=failed, run=None, planned=None, grid_available=True, failed_reason=quiet)
    assert status["reason"] == out["reason"]


# ---------- round 4 ----------
def test_a_hold_is_not_the_battery_no_longer_taking_charge():
    # The packs went quiet and the charger takes 0 W because a hold switched
    # the plug off: that is no reason to give the run up.
    run = {"started_ts": EVENING - 6 * 3600, "estimate_h": 8.0}
    quiet, idle = EVENING - 5 * 3600, EVENING - 1800
    held = decide(run=run, hold=True, packs_quiet_since=quiet, charger_idle_since=idle)
    assert held["state"] == "charging" and held["paused"] is True and held["event"] is None
    assert decide(run=run, packs_quiet_since=quiet, charger_idle_since=idle)["event"] == "failed"


def test_the_draw_carried_to_the_next_scan_is_the_last_one_in_grid_charging_still_on():
    rows = [(T0 + i * 60, 99, 900 if i < 5 else 120) for i in range(40)]
    assert fc.open_draw_ts(rows, [(T0 - 600, T0 + 3000)], T0 + 2400) == T0 + 240
    assert fc.open_draw_ts(rows, [(T0 - 600, T0 + 2000)], T0 + 2400) is None      # grid charging ended
    assert fc.open_draw_ts(rows, [(T0 - 600, T0 + 120), (T0 + 180, T0 + 3000)], T0 + 2400) == T0 + 240
    assert fc.open_draw_ts(rows, [(T0 + 600, T0 + 3000)], T0 + 2400) is None      # drew before this span
    assert fc.open_draw_ts([], [(T0, T0 + 3000)], T0 + 60) is None


def test_a_run_cut_short_with_the_plug_on_holds_the_car_even_in_test_mode():
    kwargs = {"now": EVENING, "tz": LA, "enabled": True, "every_months": 3, "last_full_ts": None,
              "failed_ts": None, "run": None, "planned": None, "grid_available": False}
    plain = fc.standing(dry_run=True, **kwargs)
    assert plain["dry_run"] is True and not fc.holds_car(plain)
    cut = fc.standing(dry_run=True, plug_left_on_until=EVENING + 7 * 86400, **kwargs)
    assert cut["plug_left_on"] is True and cut["stopping"] is True and fc.holds_car(cut)
    assert cut["reason"] == ("full charge cut short with the grid plug on; car charging waits until automatic "
                             "grid charging switches the plug off, or until Dec 11")
    assert fc.public(cut)["plug_left_on"] is True
    over = fc.standing(dry_run=True, plug_left_on_until=EVENING, **kwargs)
    assert not fc.holds_car(over)
    # Grid charging off past its week (car released) is held again while the plug may be on.
    off = fc.standing(car_hold_ends_ts=EVENING - 60, plug_left_on_until=EVENING + 60, **kwargs)
    assert off["car_released"] is False and fc.holds_car(off)
    assert not fc.holds_car(fc.standing(**{**kwargs, "enabled": False}, plug_left_on_until=EVENING + 60))


def test_a_failure_is_titled_by_what_happened():
    assert fc.failure_title("full charge stopped: could not reach 100% in 22 h of charging") == (
        "Full charge stopped: could not reach 100%")
    assert fc.failure_title("full charge stopped: the battery stopped taking charge, but the packs have not "
                            "reported since 1 PM, so 100% could not be confirmed") == (
        "Full charge stopped: 100% could not be confirmed (pack readings missing)")
    assert fc.failure_title(None) == "Full charge stopped: could not reach 100%"
