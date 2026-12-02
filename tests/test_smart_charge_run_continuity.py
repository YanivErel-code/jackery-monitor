"""A started charge is one run: no stop for a pause under an hour, no run under its minimum."""

from datetime import datetime
from itertools import pairwise
from types import SimpleNamespace

import pytest

from cost import rate_at
from smart_charge import next_check_delay
from smart_charge_schedule import MIN_CHARGE_BLOCK_S, MIN_PAUSE_S, TRIM_HEADROOM_PCT, build_schedule

WINTER = {"type": "tou", "tou_rates": [
    {"start_hour": 16, "end_hour": 21, "rate": 0.43},
    {"start_hour": 15, "end_hour": 16, "rate": 0.41},
    {"start_hour": 21, "end_hour": 24, "rate": 0.41},
    {"start_hour": 0, "end_hour": 15, "rate": 0.25},
]}
TZ_OFFSET = -8 * 3600
SUNRISE = int(datetime.fromisoformat("2026-12-02T07:00:00-08:00").timestamp())
MIDNIGHT = SUNRISE - 7 * 3600
BRIDGED = "charging now: staying on through a pause shorter than an hour"
PROTECTING = "charging now: protecting reserve and sunrise target"


def at(clock):
    """Epoch seconds of a wall-clock time on the evening of 1 December (or the morning after)."""
    if "T" in clock:
        return int(datetime.fromisoformat(clock).timestamp())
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


@pytest.mark.parametrize("updates", [
    {"unavailable": True},
    {"charge_not_before_ts": at("20:09:17")},
])
def test_a_hold_stops_a_running_charge_whatever_the_plan_says(updates):
    result = build_schedule(**evening(**updates), charging_now=True)
    assert result["action"] == "off"
    assert not any(item["start"] <= at("19:59:17") < item["end"] for item in result["planned_intervals"])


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


# Fails if: MIN_PAUSE_S = 31, 59, 61 or 90 minutes; ">" for ">=" in the pause comparison
@pytest.mark.parametrize("now, action", [
    ("2026-12-01T23:00:00-08:00", "off"),      # the plan resumes at midnight: a pause of exactly an hour is taken
    ("2026-12-01T23:00:01-08:00", "on"),       # one second less is charged through
])
def test_the_pause_limit_is_exactly_one_hour(now, action):
    inputs = evening(now=now, soc=76)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == action
    if action == "off":
        assert result["planned_intervals"][0]["start"] == MIDNIGHT
    else:
        assert BRIDGED in result["reason"] and contiguous(result["planned_intervals"])


# Fails if: bridge skipped whenever charge_not_before_ts is set, even one already past
@pytest.mark.parametrize("seconds_ago", [600, 0])
def test_a_hold_that_has_ended_does_not_stop_the_bridge(seconds_ago):
    now = evening()["now"]
    result = build_schedule(**evening(charge_not_before_ts=now - seconds_ago), charging_now=True)
    assert result["action"] == "on"
    assert BRIDGED in result["reason"] and contiguous(result["planned_intervals"])


# Fails if: blocked() consulted only for gaps after "now"
def test_no_bridge_when_the_home_takes_the_whole_outlet_from_now():
    inputs = evening()
    for hour in inputs["forecast"]["forecast"][:2]:           # 19:59:17 to 20:14:18
        hour["output_w"] = 1500
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "off"
    assert result["planned_intervals"][0]["start"] == inputs["now"] + 901


# Fails if: ">" for ">=" in blocked()
def test_a_home_load_equal_to_the_outlet_limit_blocks_the_bridge_too():
    inputs = evening()
    inputs["forecast"]["forecast"][1]["output_w"] = inputs["forecast"]["ac_supply_limit_w"]    # 20:00 to 20:14
    result = build_schedule(**inputs, charging_now=True)
    blocked_from, blocked_to = inputs["now"] + 43, inputs["now"] + 901
    assert not any(item["start"] < blocked_to and item["end"] > blocked_from
                   for item in result["planned_intervals"])


# Fails if: blocked() not gated on the bypass flag (TypeError: output_w compared with None)
def test_a_pause_is_bridged_on_a_unit_without_bypass():
    inputs = evening(soc=66)
    inputs["forecast"]["ac_input_excludes_load"] = False
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on"
    assert BRIDGED in result["reason"] and contiguous(result["planned_intervals"])


# Fails if: only the gap at "now" is filled; "bridged" set when only a later gap was filled;
#           the fill left out of the run
def test_a_short_pause_later_in_the_run_is_filled_without_the_bridge_wording():
    # 20:29:17, an hour into the run: the plan sized afresh charges ten minutes, pauses five
    # (20:39:17 to 20:44:18) and carries on.
    inputs = evening(now="2026-12-01T20:29:17-08:00", soc=53.88)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on"
    assert contiguous(result["planned_intervals"])
    assert result["planned_intervals"][-1]["end"] == SUNRISE - 300
    assert PROTECTING in result["reason"]


# Fails if: the cut may take one step, or an hour, more than the bridge added
def test_no_more_comes_off_the_end_than_the_bridge_added():
    # 19:55:10 with the battery a little ahead: the plan sized afresh starts at 20:15:00, so the
    # bridge adds 1,190 seconds. Three whole steps come off the end, never four.
    inputs = evening(now="2026-12-01T19:55:10-08:00", soc=53.76)
    result = build_schedule(**inputs, charging_now=True)
    intervals = result["planned_intervals"]
    assert intervals[0]["start"] == inputs["now"] and contiguous(intervals)
    assert intervals[-1]["end"] == SUNRISE - 900


# Fails if: forced budget cut rounded down
def test_a_fractional_budget_is_not_exceeded_by_the_bridge():
    inputs = evening(budget_seconds=39240.5)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on" and contiguous(result["planned_intervals"])
    assert seconds(result["planned_intervals"]) <= 39240.5


def later_block(**updates):
    """The incident evening with the home taking the whole outlet from 22:00 to 23:00: the run in
    progress ends at 22:00 and a second block follows it."""
    inputs = evening(**updates)
    for hour in inputs["forecast"]["forecast"]:
        if hour["ts"] == at("2026-12-01T23:00:00-08:00"):
            hour["output_w"] = 1500
    return inputs


# Fails if: cut() drops the intervals planned after the run
def test_charging_planned_after_the_run_survives_the_bridge():
    result = build_schedule(**later_block(soc=57.75), charging_now=True)
    intervals = result["planned_intervals"]
    assert result["action"] == "on" and result["plan_feasible"]
    assert BRIDGED in result["reason"]
    assert any(item["start"] == at("2026-12-01T23:00:00-08:00") for item in intervals)
    assert intervals[-1]["end"] == SUNRISE


# Fails if: the budget cap counts only the run in progress, not the block after it
def test_the_budget_cap_counts_charging_after_the_run_too():
    result = build_schedule(**later_block(budget_seconds=10 * 3600), charging_now=True)
    assert result["action"] == "on"
    assert seconds(result["planned_intervals"]) <= 10 * 3600


# Fails if: the reported path not projected again after the bridge
def test_the_reported_path_includes_the_bridged_minutes():
    inputs = evening()
    result = build_schedule(**inputs, charging_now=True)
    # The plug stays on, so the level never drops below where it is now.
    assert result["scheduled_min_soc_pct"] == round(inputs["current_soc_pct"], 1)
    assert result["scheduled_trajectory"][0]["soc"] >= round(inputs["current_soc_pct"], 1)


# Fails if: the cut checks the sunrise level only, not the reserve path
def test_nothing_comes_off_the_end_that_the_reserve_needs():
    # A 5 kWh battery with a 40% reserve, 21:15: the run ends at 22:45 and the next block starts
    # at midnight; between them the level sits just above the reserve.
    inputs = evening(now="2026-12-01T21:15:27-08:00", soc=52.29, target=90, reserve=40)
    inputs["capacity_wh"] = 5040
    inputs["forecast"]["ac_input_excludes_load"] = False
    loads = [880, 400, 880, 400, 880, 880, 400, 400, 880, 400, 400]
    assert len(loads) == len(inputs["forecast"]["forecast"])
    for hour, load in zip(inputs["forecast"]["forecast"], loads, strict=True):
        hour.update(load_w=load, output_w=200)
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on" and result["plan_feasible"]
    assert result["scheduled_min_soc_pct"] >= 40
    assert "overnight preference relaxed" not in result["reason"]
    assert {"start": at("2026-12-01T22:00:00-08:00"), "end": at("2026-12-01T22:10:00-08:00")} in result["planned_intervals"]


# Fails if: the full-battery check ignores the charge ceiling
def test_minimum_run_ends_at_the_charge_ceiling():
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=86)
    inputs["forecast"]["charge_ceiling_pct"] = 86.0
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 600)
    assert result["action"] == "off" and not result["planned_intervals"]


# Fails if: the full-battery check off by a point
def test_minimum_run_holds_just_below_full():
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=99.5)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 600)
    assert result["planned_intervals"] == [{"start": inputs["now"], "end": inputs["now"] + 600}]


# Fails if: an expired minimum block still counts as a minimum run
@pytest.mark.parametrize("expired_for", [60, 0])
def test_an_expired_minimum_block_no_longer_holds_a_covered_run(expired_for):
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=86)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] - expired_for,
                            committed_until_ts=inputs["now"] + 600)
    assert result["action"] == "off" and result["retained_charge_until_ts"] is None


# Fails if: the minimum run ignores what is left of the budget
def test_minimum_run_is_cut_to_the_budget_that_is_left():
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=86, budget_seconds=240)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 600)
    assert result["planned_intervals"] == [{"start": inputs["now"], "end": inputs["now"] + 240}]


# Fails if: "finishing the minimum run" shown when other intervals exist; held_past_cover always true
@pytest.mark.parametrize("soc, block", [(84.4, 120), (84.0, 900)])
def test_minimum_run_wording_only_when_covered_and_nothing_else_is_planned(soc, block):
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=soc)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + block)
    assert result["action"] == "on"
    assert PROTECTING in result["reason"]


# Fails if: the minimum block does not extend a shorter committed interval
def test_minimum_block_outlasts_a_shorter_committed_interval():
    inputs = evening(now="2026-12-02T05:30:00-08:00", soc=86)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + 600,
                            committed_until_ts=inputs["now"] + 120)
    assert result["planned_intervals"] == [{"start": inputs["now"], "end": inputs["now"] + 600}]


# Fails if: no bridge when a minimum block or a committed interval is passed (what server.py passes
#           while a run is young); only the gap at "now" filled
def test_a_whole_evening_with_the_servers_inputs_is_one_run_and_plans_no_short_pause():
    # test_a_whole_evening_of_replans_is_one_run, called the way server.py calls the planner:
    # min_block_until_ts is the first ON plus the minimum block while that is ahead, and
    # committed_until_ts the end of the previous plan's interval that holds "now".
    start = at("2026-12-01T19:29:17-08:00")
    soc, previous, previous_now = 51.0, None, None
    for tick in range(0, MIDNIGHT - start, 300):
        now = start + tick
        inputs = evening(now=now, soc=soc)
        extra = {}
        if tick > 0:
            extra["charging_now"] = True
            if start + MIN_CHARGE_BLOCK_S > now:
                extra["min_block_until_ts"] = start + MIN_CHARGE_BLOCK_S
            for item in previous["planned_intervals"]:
                if item["start"] <= previous_now <= now < item["end"] and item["end"] - item["start"] <= 3600:
                    extra["committed_until_ts"] = item["end"]
                    break
        result = build_schedule(**inputs, **extra)
        assert result["action"] == "on", f"plug switched off {tick // 60} minutes into the run"
        if tick > 0:
            pauses = [later["start"] - earlier["end"] for earlier, later in pairwise(result["planned_intervals"])]
            assert not [pause for pause in pauses if 0 < pause < 3600], \
                f"a pause under an hour is planned {tick // 60} minutes into the run"
        previous, previous_now = result, now
        soc += 0.24


# Fails if: the cut keeps an empty piece when it ends exactly on an interval boundary
def test_a_cut_that_ends_on_an_interval_boundary_leaves_no_empty_interval():
    # 23:47 with the overnight block due at midnight: 780 seconds are bridged and two steps come
    # off the end, which was 05:10, so the cut ends exactly where the last hour starts.
    inputs = evening(now="2026-12-01T23:47:00-08:00", soc=73.5)
    result = build_schedule(**inputs, charging_now=True)
    intervals = result["planned_intervals"]
    assert intervals[0]["start"] == inputs["now"] and contiguous(intervals)
    assert intervals[-1] == {"start": SUNRISE - 3 * 3600, "end": SUNRISE - 2 * 3600}      # 04:00 to 05:00
    assert all(item["end"] > item["start"] for item in intervals)


def test_one_second_short_of_budget_at_an_hour_boundary_is_not_planned_every_second():
    # 22:00:00, nine hours to sunrise, and a budget 0.4 s short of that. The
    # missing second opened a hole at "now"; filled as an interval of its own
    # it ended one second later, and so did the next plan, until midnight.
    inputs = evening(now="22:00:00", soc=30, budget_seconds=9 * 3600 - 0.4)
    result = build_schedule(**inputs, charging_now=True)
    intervals = result["planned_intervals"]
    assert result["action"] == "on" and contiguous(intervals)
    assert intervals[0] == {"start": inputs["now"], "end": inputs["now"] + 901}
    assert seconds(intervals) <= inputs["budget_seconds"]
    plan = SimpleNamespace(planned_intervals=intervals, action="on", decided_at=inputs["now"],
                           remaining_charge_seconds=inputs["budget_seconds"])
    assert next_check_delay([plan], now=inputs["now"]) == 300


@pytest.mark.parametrize("block", [300, 1500])
def test_minimum_run_on_a_battery_under_the_reserve_keeps_the_whole_plan(block):
    # The forecaster reports an interval's length to six decimals, so its
    # simulated end and its clock end differ by a millisecond or two. Checked
    # at the end of the minimum run against a best path with no point there,
    # that read as a reserve breach nothing could repair: the plan shrank to
    # the minimum run and showed 0% at sunrise.
    inputs = evening(now="15:19:59", soc=5.2, reserve=10, target=50)
    hours = inputs["forecast"]["forecast"]
    first = {**hours[1], "duration_h": round((hours[1]["ts"] - inputs["now"]) / 3600, 6)}
    inputs["forecast"]["forecast"] = [first, *hours[2:]]
    fresh = build_schedule(**inputs, charging_now=True)
    result = build_schedule(**inputs, charging_now=True, min_block_until_ts=inputs["now"] + block)
    assert result["action"] == "on"
    assert seconds(result["planned_intervals"]) == seconds(fresh["planned_intervals"]) > 15 * 3600
    assert result["scheduled_sunrise_soc_pct"] == fresh["scheduled_sunrise_soc_pct"] > 40
    assert result["scheduled_min_soc_pct"] == 5.2


@pytest.mark.parametrize("soc", [60.9, 62.0, 64.0, 66.0])
def test_a_pause_is_bridged_where_local_midnight_falls_inside_a_forecast_interval(soc):
    # A time zone on the half hour (UTC+05:30), 23:10 local, a charge running
    # and a few minutes still wanted before midnight. The forecast hour that
    # holds local midnight is split there, and that edge used to be a float,
    # which the bridge could not count in steps: the tick was skipped.
    offset = 5 * 3600 + 1800
    sunrise = int(datetime.fromisoformat("2026-12-02T07:00:00+05:30").timestamp())
    now = int(datetime.fromisoformat("2026-12-01T23:10:00+05:30").timestamp())
    edges = sorted({now, now + 901, *range(now // 3600 * 3600 + 3600, sunrise, 3600), sunrise})
    inputs = evening(soc=soc, tz_offset_seconds=offset)
    inputs.update(now=now, sunrise=sunrise)
    inputs["forecast"]["forecast"] = [
        {"ts": end, "duration_h": round((end - begin) / 3600, 6), "solar_w": 0, "load_w": 880, "output_w": 480}
        for begin, end in pairwise(edges)]
    result = build_schedule(**inputs, charging_now=True)
    assert result["action"] == "on"
    assert all(isinstance(edge, int) for item in result["planned_intervals"] for edge in item.values())
    # The plan of an idle plug starts its overnight block at that split.
    idle = build_schedule(**inputs)["planned_intervals"]
    assert sunrise - 7 * 3600 in {item["start"] for item in idle}
    assert all(isinstance(edge, int) for item in idle for edge in item.values())
