"""A started charge is one run: no stop for a pause under an hour, no run under its minimum."""

from datetime import datetime
from itertools import pairwise

import pytest

from cost import rate_at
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


def evening(now="2026-12-01T19:59:17-08:00", soc=52.667, **updates):
    """The planner's inputs at 19:59:17 on 2026-12-01, rounded.

    A 30 kWh battery, an 80% sunrise target the seven cheap overnight hours
    cannot reach alone, and a charge that began at 19:29. The forecast's first
    15 minutes are their own interval, as the load nowcast makes them."""
    now_ts = int(datetime.fromisoformat(now).timestamp())
    edges = sorted({now_ts, now_ts + 901, *range(now_ts // 3600 * 3600 + 3600, SUNRISE + 1, 3600)})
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
    assert intervals[0] == {"start": inputs["now"], "end": inputs["now"] + 301}
    assert intervals[-1]["end"] == SUNRISE - 300
    assert 80 + TRIM_HEADROOM_PCT <= result["scheduled_sunrise_soc_pct"] < 80 + TRIM_HEADROOM_PCT + 0.3


def test_nothing_comes_off_the_end_that_the_sunrise_target_needs():
    # A quiet home in the bridged minutes: charging through them stores less
    # than the same minutes at the end of the night would have.
    inputs = evening(soc=53.1)
    for hour in inputs["forecast"]["forecast"][:2]:
        hour.update(output_w=0, load_w=400)
    result = build_schedule(**inputs, charging_now=True)
    intervals = result["planned_intervals"]
    assert intervals[0] == {"start": inputs["now"], "end": inputs["now"] + 901}
    assert intervals[-1]["end"] == SUNRISE - 600        # not the 900 seconds that were added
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
    inputs = evening(now="2026-12-01T22:30:00-08:00", soc=soc)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "off"
    assert result["planned_intervals"][0]["start"] == MIDNIGHT
    assert result["plan_feasible"]


@pytest.mark.parametrize("updates", [
    {"unavailable": True},
    {"charge_not_before_ts": int(datetime.fromisoformat("2026-12-01T20:09:17-08:00").timestamp())},
])
def test_a_hold_stops_a_running_charge_whatever_the_plan_says(updates):
    result = build_schedule(**evening(**updates), charging_now=True)
    assert result["action"] == "off"
    assert not any(item["start"] <= evening()["now"] < item["end"] for item in result["planned_intervals"])


def test_no_bridge_through_minutes_when_the_home_takes_the_whole_outlet():
    inputs = evening()
    inputs["forecast"]["forecast"][1]["output_w"] = 1500      # 20:00 to 20:14
    result = build_schedule(**inputs, charging_now=True)
    blocked_from, blocked_to = inputs["now"] + 43, inputs["now"] + 901
    assert not any(item["start"] < blocked_to and item["end"] > blocked_from
                   for item in result["planned_intervals"])


@pytest.mark.parametrize("budget_hours", [10.9, 10.5])
def test_the_duration_budget_stays_a_hard_limit_when_a_pause_is_bridged(budget_hours):
    inputs = evening(budget_seconds=budget_hours * 3600)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on"
    assert contiguous(result["planned_intervals"])
    assert seconds(result["planned_intervals"]) <= budget_hours * 3600


def test_minimum_run_holds_at_the_dearest_tariff():
    # 18:10, peak rate, and the forecast now says the overnight hours suffice.
    inputs = evening(now="2026-12-01T18:10:00-08:00", soc=90)
    fresh = build_schedule(**inputs)
    assert fresh["action"] == "off" and fresh["planned_intervals"][0]["start"] == MIDNIGHT
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 1500)
    assert result["action"] == "on"
    assert rate_at(WINTER, inputs["now"], TZ_OFFSET) == 0.43
    assert result["planned_intervals"][0] == {"start": inputs["now"], "end": inputs["now"] + 901}
    assert result["retained_charge_until_ts"] == inputs["now"] + 901


def test_minimum_run_holds_once_the_target_is_covered_but_not_on_a_full_battery():
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=86)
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
    {"charge_not_before_ts": int(datetime.fromisoformat("2026-12-02T05:40:00-08:00").timestamp())},
])
def test_minimum_run_still_obeys_holds_and_the_budget(updates):
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=86, **updates)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 600)
    assert result["action"] == "off"
    assert result["retained_charge_until_ts"] is None


def test_a_whole_evening_of_replans_is_one_run():
    # Every five minutes from the start of the charge to midnight, with the
    # battery a little ahead of the plan each time (what a real charge does):
    # the plug never goes off.
    start = int(datetime.fromisoformat("2026-12-01T19:29:17-08:00").timestamp())
    soc = 51.0
    for tick in range(0, MIDNIGHT - start, 300):
        now = start + tick
        inputs = evening(soc=soc)
        inputs["now"] = now
        edges = sorted({now, now + 901, *range(now // 3600 * 3600 + 3600, SUNRISE + 1, 3600)})
        inputs["forecast"]["forecast"] = [
            {"ts": end, "duration_h": (end - begin) / 3600, "solar_w": 0, "load_w": 880, "output_w": 480}
            for begin, end in pairwise(edges)]
        result = build_schedule(**inputs, charging_now=tick > 0)
        assert result["action"] == "on", f"plug switched off {tick // 60} minutes into the run"
        soc += 0.24      # five minutes of charging, plus a little
