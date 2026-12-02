"""A started charge is one run: no stop for a pause under an hour, no run under its minimum."""

from datetime import datetime
from itertools import pairwise
from types import SimpleNamespace

import pytest

from cost import rate_at
from smart_charge import next_check_delay
from smart_charge_schedule import MIN_PAUSE_S, TRIM_HEADROOM_PCT, build_schedule

WINTER = {"type": "tou", "tou_rates": [
    {"start_hour": 16, "end_hour": 21, "rate": 0.43},
    {"start_hour": 15, "end_hour": 16, "rate": 0.41},
    {"start_hour": 21, "end_hour": 24, "rate": 0.41},
    {"start_hour": 0, "end_hour": 15, "rate": 0.25},
]}
TZ_OFFSET = -8 * 3600
SUNRISE = int(datetime.fromisoformat("2026-12-02T07:00:00-08:00").timestamp())
MIDNIGHT = SUNRISE - 7 * 3600


def at(clock):
    """Epoch seconds of a wall-clock time on the evening of 1 December (or the morning after)."""
    day = "2026-12-02" if clock < "12" else "2026-12-01"
    return int(datetime.fromisoformat(f"{day}T{clock}-08:00").timestamp())


def evening(now="19:59:17", soc=52.667, **updates):
    """The planner's inputs at 19:59:17 on 2026-12-01, rounded.

    A 30 kWh battery, an 80% sunrise target the seven cheap overnight hours
    cannot reach alone, and a charge that began at 19:29. The forecast's first
    15 minutes are their own interval, as the load nowcast makes them."""
    now_ts = at(now) if isinstance(now, str) else now
    edges = sorted({now_ts, now_ts + 901, *range(int(now_ts) // 3600 * 3600 + 3600, SUNRISE + 1, 3600)})
    hours = [{"ts": end, "duration_h": (end - start) / 3600, "solar_w": 0, "load_w": 880, "output_w": 480}
             for start, end in pairwise(edges)]
    return {
        "forecast": {"forecast": hours, "charge_efficiency": 0.863,
                     "ac_input_excludes_load": True, "ac_supply_limit_w": 1400},
        "current_soc_pct": soc, "capacity_wh": 30240, "now": now_ts, "sunrise": SUNRISE,
        "target": 80, "reserve": 5, "power_w": 960, "budget_seconds": 24 * 3600,
        "cost_plan": WINTER, "tz_offset_seconds": TZ_OFFSET, "charge_not_before_ts": None,
        "unavailable": False, "margin_seconds": 3600, **updates,
    }


def contiguous(intervals):
    return all(later["start"] == earlier["end"] for earlier, later in pairwise(intervals))


def seconds(intervals):
    return sum(interval["end"] - interval["start"] for interval in intervals)


def test_running_charge_is_not_stopped_for_a_five_minute_pause():
    # That evening the plan sized afresh began five minutes after "now": the
    # plug went off at 19:59 and back on at 20:09.
    inputs = evening()
    result = build_schedule(**inputs, charging_now=True)
    intervals = result["planned_intervals"]
    assert result["action"] == "on"
    assert "staying on through a pause shorter than an hour" in result["reason"]
    assert intervals[0]["start"] == inputs["now"]
    assert contiguous(intervals)
    assert result["plan_feasible"] and result["scheduled_min_soc_pct"] >= 5


def test_what_the_bridge_adds_comes_off_the_end_of_the_run():
    inputs = evening()
    result = build_schedule(**inputs, charging_now=True)
    intervals = result["planned_intervals"]
    # Five minutes were charged through, so the night ends five minutes early
    # and the battery is not taken past the headroom above the target.
    assert intervals[0]["start"] == inputs["now"] and contiguous(intervals)
    assert intervals[-1]["end"] == SUNRISE - 300
    assert 80 + TRIM_HEADROOM_PCT <= result["scheduled_sunrise_soc_pct"] < 80 + TRIM_HEADROOM_PCT + 0.3


def test_a_bridged_run_keeps_the_forecast_s_own_interval_edges():
    # No interval edge of its own: the controller plans again at every edge.
    inputs = evening()
    result = build_schedule(**inputs, charging_now=True)
    forecast_edges = {int(hour["ts"]) for hour in inputs["forecast"]["forecast"]}
    intervals = result["planned_intervals"]
    assert intervals[0] == {"start": inputs["now"], "end": at("20:00:00")}
    assert intervals[1] == {"start": at("20:00:00"), "end": inputs["now"] + 901}
    assert all(interval["end"] in forecast_edges for interval in intervals[:-1])
    assert all(interval["end"] - interval["start"] <= 3600 for interval in intervals)


def test_nothing_comes_off_the_end_that_the_sunrise_target_needs():
    # A quiet home in the bridged minutes: charging through them stores less
    # than the same minutes at the end of the night would have.
    inputs = evening(soc=53.1)
    for hour in inputs["forecast"]["forecast"][:2]:
        hour.update(output_w=0, load_w=400)
    result = build_schedule(**inputs, charging_now=True)
    intervals = result["planned_intervals"]
    assert "staying on through a pause" in result["reason"]
    assert intervals[0]["start"] == inputs["now"] and contiguous(intervals)
    assert intervals[-1]["end"] == SUNRISE - 600        # 901 seconds were added, 600 come off
    assert result["scheduled_sunrise_soc_pct"] >= 80 + TRIM_HEADROOM_PCT
    assert result["plan_feasible"]


def test_idle_plug_still_waits_for_the_planned_start():
    inputs = evening()
    result = build_schedule(**inputs)
    assert result["action"] == "off"
    assert inputs["now"] < result["planned_intervals"][0]["start"] < inputs["now"] + MIN_PAUSE_S


@pytest.mark.parametrize("soc", [74, 76, 78, 79])
def test_a_pause_of_an_hour_or_more_is_still_taken(soc):
    # 22:30 and the cheap overnight hours can now supply the rest: stopping
    # until midnight moves that energy from 41 cents to 25.
    inputs = evening(now="22:30:00", soc=soc)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "off"
    assert result["planned_intervals"][0]["start"] == MIDNIGHT
    assert result["plan_feasible"]


def test_the_pause_limit_is_one_hour_to_the_second():
    exactly = build_schedule(**evening(now="23:00:00", soc=78), charging_now=True)
    assert exactly["action"] == "off" and exactly["planned_intervals"][0]["start"] == MIDNIGHT
    just_under = build_schedule(**evening(now="23:00:01", soc=78), charging_now=True)
    assert just_under["action"] == "on"
    assert just_under["planned_intervals"][0]["start"] == at("23:00:01")
    assert contiguous(just_under["planned_intervals"])
    assert MIN_PAUSE_S == 3600


@pytest.mark.parametrize("updates", [
    {"unavailable": True},
    {"charge_not_before_ts": at("20:09:17")},
])
def test_a_hold_stops_a_running_charge_whatever_the_plan_says(updates):
    result = build_schedule(**evening(**updates), charging_now=True)
    assert result["action"] == "off"
    assert not any(item["start"] <= at("19:59:17") < item["end"] for item in result["planned_intervals"])


def test_a_hold_that_has_ended_no_longer_stops_the_bridge():
    result = build_schedule(**evening(charge_not_before_ts=at("19:49:17")), charging_now=True)
    assert result["action"] == "on"
    assert "staying on through a pause" in result["reason"]


def test_no_bridge_through_minutes_when_the_home_takes_the_whole_outlet():
    inputs = evening()
    inputs["forecast"]["forecast"][1]["output_w"] = 1500      # 20:00 to 20:14
    result = build_schedule(**inputs, charging_now=True)
    blocked_from, blocked_to = at("20:00:00"), inputs["now"] + 901
    assert not any(item["start"] < blocked_to and item["end"] > blocked_from
                   for item in result["planned_intervals"])


@pytest.mark.parametrize("budget_hours", [10.9, 10.5])
def test_the_duration_budget_stays_a_hard_limit_when_a_pause_is_bridged(budget_hours):
    inputs = evening(budget_seconds=budget_hours * 3600)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on"
    assert contiguous(result["planned_intervals"])
    assert seconds(result["planned_intervals"]) <= budget_hours * 3600


def test_a_binding_duration_budget_does_not_make_the_controller_plan_every_few_seconds():
    # With the budget binding, the part of the plan that falls in the current
    # forecast interval starts a fixed two seconds after "now" for as long as
    # the plug is on. Bridged as an interval of its own, that edge made the
    # controller plan again two seconds later, about 1,800 times an hour.
    start, budget = at("19:40:00"), 40798
    assert build_schedule(**evening(now=start, soc=45, budget_seconds=budget))[
        "planned_intervals"][0]["start"] == start + 2
    now, evaluations = start, 0
    while now < start + 1800:
        inputs = evening(now=now, soc=45, budget_seconds=budget - (now - start))
        result = build_schedule(**inputs, charging_now=True)
        assert result["action"] == "on"
        assert seconds(result["planned_intervals"]) <= inputs["budget_seconds"]
        evaluations += 1
        plan = SimpleNamespace(planned_intervals=result["planned_intervals"], action="on",
                               decided_at=now, remaining_charge_seconds=inputs["budget_seconds"])
        now += max(1, round(next_check_delay([plan], now=now)))
    assert evaluations <= 9         # a five-minute loop makes six in half an hour


def test_times_with_fractions_of_a_second_are_planned_like_whole_ones():
    whole = build_schedule(**evening(), charging_now=True)
    inputs = evening(now=float(at("19:59:17")))
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on"
    assert result["planned_intervals"] == whole["planned_intervals"]


def test_minimum_run_holds_at_the_dearest_tariff():
    # 18:10, peak rate, and the forecast now says the overnight hours suffice.
    inputs = evening(now="18:10:00", soc=90)
    fresh = build_schedule(**inputs)
    assert fresh["action"] == "off" and fresh["planned_intervals"][0]["start"] == MIDNIGHT
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 1500)
    assert result["action"] == "on"
    assert rate_at(WINTER, inputs["now"], TZ_OFFSET) == 0.43
    assert result["planned_intervals"][0] == {"start": inputs["now"], "end": inputs["now"] + 901}
    assert result["retained_charge_until_ts"] == inputs["now"] + 901


def test_minimum_run_holds_once_the_target_is_covered_but_not_on_a_full_battery():
    inputs = evening(now="05:30:00", soc=86)
    covered = build_schedule(**inputs, charging_now=True)
    assert covered["action"] == "off" and not covered["planned_intervals"]
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 600)
    assert result["action"] == "on"
    assert result["planned_intervals"] == [{"start": inputs["now"], "end": inputs["now"] + 600}]
    assert "finishing the minimum run" in result["reason"]
    full = build_schedule(**{**inputs, "current_soc_pct": 100}, charging_now=True,
                          min_block_until_ts=inputs["now"] + 600)
    assert full["action"] == "off" and not full["planned_intervals"]


@pytest.mark.parametrize("updates", [
    {"unavailable": True},
    {"budget_seconds": 0},
    {"charge_not_before_ts": at("05:40:00")},
])
def test_minimum_run_still_obeys_holds_and_the_budget(updates):
    inputs = evening(now="05:30:00", soc=86, **updates)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 600)
    assert result["action"] == "off"
    assert result["retained_charge_until_ts"] is None


def test_a_whole_evening_of_replans_is_one_run():
    # Every five minutes from the start of the charge to midnight, with the
    # battery a little ahead of the plan each time (what a real charge does):
    # the plug never goes off.
    start, soc = at("19:29:17"), 51.0
    for tick in range(0, MIDNIGHT - start, 300):
        result = build_schedule(**evening(now=start + tick, soc=soc), charging_now=tick > 0)
        assert result["action"] == "on", f"plug switched off {tick // 60} minutes into the run"
        soc += 0.24      # five minutes of charging, plus a little
