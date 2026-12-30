"""V2 dashboard overview: headline states, plan summary, rates and activity."""

from __future__ import annotations

import itertools

import ui_overview

TZ = -8 * 3600
# 2026-11-20 14:35 PST. Winter rates: off-peak until 15:00, peak 16-21.
NOW = 1795214100.0
DAY_START = NOW - (14 * 3600 + 35 * 60)
MIDNIGHT = DAY_START + 86400
SUNRISE = MIDNIGHT + 7 * 3600
PLAN = {"type": "tou", "tou_rates": [
    {"start_hour": 0, "end_hour": 15, "rate": 0.25},
    {"start_hour": 15, "end_hour": 16, "rate": 0.41},
    {"start_hour": 16, "end_hour": 21, "rate": 0.43},
    {"start_hour": 21, "end_hour": 24, "rate": 0.41},
]}
CONFIG = {"mode": "active", "target_sunrise_soc_pct": 50, "reserve_soc_pct": 10.0,
          "kasa_device_host": "192.168.3.109", "ac_supply_limit_w": 1750.0,
          "lg_interlock_enabled": True, "max_charge_w": 939.0}


def _decision(**over):
    return {"decided_at": int(NOW) - 20, "action": "off", "executed": True, "reason": "waiting",
            "current_soc_pct": 50.7, "predicted_sunrise_soc_pct": 3.0,
            "target_sunrise_soc_pct": 50.0, "sunrise_ts": SUNRISE, **over}


def _snapshot(**over):
    hourly = [{"start": MIDNIGHT + h * 3600, "end": MIDNIGHT + (h + 1) * 3600} for h in range(7)]
    return {"capacity_wh": 30240, "system_soc_pct": 50.7, "tz_offset_seconds": TZ,
            "charge_rate": {"value": 939.0}, "model": {"charge_efficiency": 0.871},
            "planned_intervals": hourly,
            "schedule_projection": {"scheduled_sunrise_soc_pct": 52.4, "scheduled_min_soc_pct": 34.7,
                                    "reserve_soc_pct": 10.0, "plan_feasible": True, "warnings": []},
            "lg_protection": {"blocked_now": False, "appliances": []},
            "charge_verification": {"status": "idle"},
            "baseline_forecast": [], **over}


def _overview(decision=None, snapshot=None, config=CONFIG, **kwargs):
    return ui_overview.build_overview(
        now=NOW, device_sn="SN", decision=decision or _decision(), snapshot=snapshot or _snapshot(),
        config=config, cost_plan=PLAN, tz_offset_seconds=TZ, day_start=DAY_START, **kwargs)


def test_scheduled_headline_names_next_start_and_off_peak_rate():
    out = _overview()
    assert out["headline"]["state"] == "scheduled"
    assert out["headline"]["tone"] == "ok"
    assert out["headline"]["title"] == "Not charging. Next charge starts at 12 AM."
    assert "dip to about 35% and be at 52% by sunrise at 7 AM" in out["headline"]["detail"]
    assert "Every planned hour is at the $0.25 off-peak rate." in out["headline"]["detail"]


def test_hourly_slots_merge_into_one_block_with_cost_estimate():
    plan = _overview()["plan"]
    assert plan["blocks"] == [{"start": MIDNIGHT, "end": SUNRISE}]
    assert plan["minutes"] == 420
    assert plan["est_kwh"] == 6.6          # 7 h at 939 W
    assert plan["est_cost"] == 1.64        # all at $0.25


def test_solar_enough_when_nothing_is_planned():
    out = _overview(decision=_decision(predicted_sunrise_soc_pct=58.0),
                    snapshot=_snapshot(planned_intervals=[]))
    assert out["headline"]["state"] == "solar_enough"
    assert out["headline"]["title"] == "No grid charging needed."
    assert "about 58% by sunrise" in out["headline"]["detail"]
    assert out["plan"]["blocks"] == [] and out["plan"]["est_cost"] == 0


def test_laundry_hold_names_the_appliance_and_flags_reserve_risk():
    lg = {"blocked_now": True, "expected_finish_ts": NOW + 1800, "charge_not_before_ts": NOW + 2100,
          "soc_at_finish_pct": 8.5, "appliances": [{"device_id": "d1", "activity": "active"},
                                                   {"device_id": "w1", "activity": "off"}]}
    proj = {"scheduled_sunrise_soc_pct": 50.4, "scheduled_min_soc_pct": 8.3, "reserve_soc_pct": 10.0,
            "plan_feasible": False, "warnings": ["Reserve 10% cannot be maintained by this plan"]}
    out = _overview(snapshot=_snapshot(lg_protection=lg, schedule_projection=proj),
                    appliance_aliases={"d1": "Dryer", "w1": "Washer"})
    assert out["headline"]["state"] == "hold"
    assert out["headline"]["tone"] == "alert"
    assert out["headline"]["title"] == "Grid charging is on hold while the dryer runs."
    assert "around 3:05 PM; charging can resume at 3:10 PM" in out["headline"]["detail"]
    assert "below the 10% reserve" in out["headline"]["detail"]
    assert out["laundry"]["blocked"] is True and out["laundry"]["names"] == "the dryer"


def test_laundry_hold_without_a_finish_estimate_still_explains_the_risk():
    lg = {"blocked_now": True, "expected_finish_ts": None, "charge_not_before_ts": None,
          "appliances": [{"device_id": "d1", "activity": "active"}, {"device_id": "w1", "activity": "active"}]}
    proj = {"scheduled_sunrise_soc_pct": 0.0, "scheduled_min_soc_pct": 0.0, "reserve_soc_pct": 10.0,
            "plan_feasible": False, "warnings": ["Reserve 10% cannot be maintained by this plan"]}
    head = _overview(snapshot=_snapshot(lg_protection=lg, schedule_projection=proj, planned_intervals=[]),
                     appliance_aliases={"d1": "Dryer", "w1": "Washer"})["headline"]
    assert head["title"] == "Grid charging is on hold while the dryer and washer run."
    assert head["detail"] == ("The battery is on course to fall below the 10% reserve before charging "
                              "can resume. Pause the appliance or reduce other loads.")
    assert head["tone"] == "alert"


def test_charging_headline_distinguishes_cheap_from_peak_charging():
    on = _decision(action="on", executed=True)
    cheap = _overview(decision=on, snapshot=_snapshot(
        planned_intervals=[{"start": NOW - 600, "end": NOW + 1500}]))
    assert cheap["headline"]["title"] == "Charging from the grid at $0.25 until 3 PM."
    peak = ui_overview.build_overview(
        now=NOW + 2 * 3600, device_sn="SN", decision=on,
        snapshot=_snapshot(planned_intervals=[{"start": NOW + 7000, "end": NOW + 9000}]),
        config=CONFIG, cost_plan=PLAN, tz_offset_seconds=TZ, day_start=DAY_START)
    assert peak["headline"]["state"] == "charging_peak"
    assert peak["headline"]["title"] == "Charging now at the $0.43 rate to protect the 10% reserve."


def _peak_headline(levels, **decision):
    """The headline at 22:35, charging at the $0.41 rate, with the battery's path if left alone
    given as (hour of the night, level) pairs: hour 22 ends at 23:00, hour 24 at 01:00."""
    path = [{"ts": DAY_START + (hour + 1) * 3600, "duration_h": 1.0, "predicted_soc": level}
            for hour, level in levels]
    return ui_overview.build_overview(
        now=NOW + 8 * 3600, device_sn="SN", decision=_decision(action="on", executed=True, **decision),
        snapshot=_snapshot(planned_intervals=[{"start": NOW + 8 * 3600 - 600, "end": SUNRISE}],
                           baseline_forecast=path),
        config=CONFIG, cost_plan=PLAN, tz_offset_seconds=TZ, day_start=DAY_START)["headline"]


def test_peak_charging_for_the_sunrise_target_does_not_claim_the_reserve():
    # 1 December 2026: left alone the battery would go from 51% to 26% by
    # sunrise, nowhere near the reserve. The dearer rate is paid for the target.
    head = _peak_headline([(22, 49.0), (23, 46.0), (24, 43.0), (28, 31.0), (30, 26.0)],
                          target_sunrise_soc_pct=80.0, predicted_sunrise_soc_pct=26.0)
    assert head["state"] == "charging_peak" and head["tone"] == "warn"
    assert head["title"] == "Charging now at the $0.41 rate to reach 80% by sunrise."


def test_peak_charging_names_the_reserve_only_when_it_is_at_stake_before_the_cheap_rate():
    # Below the 10% reserve before midnight, when the $0.25 rate begins.
    soon = _peak_headline([(22, 11.0), (23, 8.0), (24, 5.0)], predicted_sunrise_soc_pct=0.0)
    assert soon["title"] == "Charging now at the $0.41 rate to protect the 10% reserve."
    # Below it only at 5 AM: the cheap hours from midnight can deal with that.
    later = _peak_headline([(22, 30.0), (23, 27.0), (24, 24.0), (28, 12.0), (29, 9.0)],
                           predicted_sunrise_soc_pct=5.0)
    assert later["title"] == "Charging now at the $0.41 rate to reach 50% by sunrise."
    # Touching the reserve is not below it.
    assert "reach 50%" in _peak_headline([(22, 10.0)], predicted_sunrise_soc_pct=20.0)["title"]
    assert "protect the 10% reserve" in _peak_headline([(22, 9.9)], predicted_sunrise_soc_pct=20.0)["title"]


def test_peak_charging_with_no_saved_path_goes_by_where_the_night_would_end():
    assert _peak_headline([], predicted_sunrise_soc_pct=3.0)["title"] == (
        "Charging now at the $0.41 rate to protect the 10% reserve.")
    assert _peak_headline([], predicted_sunrise_soc_pct=30.0)["title"] == (
        "Charging now at the $0.41 rate to reach 50% by sunrise.")
    assert _peak_headline([], predicted_sunrise_soc_pct=30.0, target_sunrise_soc_pct=None)["title"] == (
        "Charging now at the $0.41 rate.")


def test_plug_on_without_charging_outranks_everything():
    out = _overview(decision=_decision(action="on"),
                    snapshot=_snapshot(charge_verification={"status": "not_charging"}))
    assert out["headline"]["state"] == "not_charging"
    assert out["headline"]["tone"] == "alert"


def test_inactive_mode_hides_the_stale_plan():
    out = _overview(config={**CONFIG, "mode": "off"})
    assert out["headline"]["state"] == "manual"
    assert out["plan"]["blocks"] == [] and out["projection"] == []


def test_rate_segments_cover_history_and_next_day_with_tiers():
    rates = _overview()["rates"]
    assert rates[0]["start"] == NOW - 6 * 3600 and rates[-1]["end"] == NOW + 24 * 3600
    assert [(s["rate"], s["tier"]) for s in rates] == [
        (0.25, "low"), (0.41, "mid"), (0.43, "peak"), (0.41, "mid"), (0.25, "low")]
    assert all(a["end"] == b["start"] for a, b in itertools.pairwise(rates))


def test_grid_today_splits_purchases_by_rate_and_lists_empty_tiers():
    rows = [{"ts": DAY_START + 13 * 3600, "ac_input_wh": 1000.0},
            {"ts": DAY_START + 17 * 3600, "ac_input_wh": 500.0},
            {"ts": DAY_START - 3600, "ac_input_wh": 9999.0}]     # yesterday: ignored
    today = _overview(hourly_rows=rows)["grid_today"]
    assert today["kwh"] == 1.5 and today["cost"] == round(0.25 + 0.215, 2)
    assert [(t["tier"], t["kwh"]) for t in today["tiers"]] == [("low", 1.0), ("mid", 0.0), ("peak", 0.5)]


def test_projection_adds_planned_charging_to_the_no_charge_forecast():
    forecast = [{"ts": NOW + (i + 1) * 3600, "duration_h": 1.0, "net_w": -500.0} for i in range(17)]
    points = _overview(snapshot=_snapshot(baseline_forecast=forecast))["projection"]
    assert points[0] == {"ts": NOW, "soc": 50.7}
    by_ts = {p["ts"]: p["soc"] for p in points}
    # 9 h of pure drain at 500 W, then partial hours that overlap the midnight block.
    assert by_ts[NOW + 9 * 3600] == round(50.7 - 9 * 500 / 30240 * 100, 1)
    assert by_ts[NOW + 17 * 3600] > by_ts[NOW + 10 * 3600]


def test_charge_estimate_includes_home_use_the_grid_carries():
    forecast = [{"ts": MIDNIGHT + (h + 1) * 3600, "duration_h": 1.0, "net_w": -500.0, "output_w": 500.0}
                for h in range(-12, 8)]
    plain = _overview(snapshot=_snapshot(baseline_forecast=forecast))["plan"]
    bypass = _overview(snapshot=_snapshot(baseline_forecast=forecast),
                       config={**CONFIG, "ac_input_excludes_load": True})["plan"]
    assert plain["est_kwh"] == round(7 * 0.939, 1)
    assert bypass["est_kwh"] == round(7 * (0.939 + 0.5), 1)
    assert bypass["est_cost"] > plain["est_cost"]


def test_projection_follows_the_validated_path_then_the_forecast():
    """The chart line must agree with the sunrise number, which comes from the
    scheduler's own trajectory, not from a re-integration of the hourly rows."""
    forecast = [{"ts": NOW + (i + 1) * 3600, "duration_h": 1.0, "net_w": -500.0} for i in range(17)]
    path = [{"ts": NOW + 3600, "soc": 49.0}, {"ts": NOW + 2 * 3600, "soc": 58.0},
            {"ts": NOW + 3 * 3600, "soc": 52.4}]
    snapshot = _snapshot(baseline_forecast=forecast)
    snapshot["schedule_projection"]["scheduled_trajectory"] = path
    points = _overview(snapshot=snapshot)["projection"]
    assert points[:4] == [{"ts": NOW, "soc": 50.7}, *path]
    # Past the validated path the hourly forecast carries on from where it ended.
    assert points[4] == {"ts": NOW + 4 * 3600, "soc": round(52.4 - 500 / 30240 * 100, 1)}
    assert len(points) == 1 + 17


def test_activity_reports_changes_not_ticks():
    def row(offset, action, reason, soc):
        return {"decided_at": int(NOW) + offset, "action": action, "executed": True,
                "reason": reason, "current_soc_pct": soc}
    rows = [row(0, "off", "LG 240 V interlock: Dryer is ON", 46.8),
            row(30, "off", "LG 240 V interlock: Dryer is ON", 46.7),
            row(10800, "off", "waiting for next validated charge interval", 39.3),
            row(12600, "on", "overnight-first plan", 41.3),
            row(12630, "on", "overnight-first plan", 41.4),
            row(17100, "off", "waiting", 50.7)]
    events = ui_overview.activity(rows, TZ)
    assert [e["kind"] for e in events] == ["charge_end", "charge_start", "hold_end"]
    assert events[0]["detail"] == "75 minutes · 41% to 51%"
    assert "180 minutes on hold" in events[2]["detail"]


def _tick(offset, action, executed=True, reason="overnight-first plan", soc=60.0, **over):
    return {"decided_at": int(NOW) + offset, "mode": "active", "action": action, "executed": executed,
            "reason": reason, "current_soc_pct": soc, **over}


def test_an_unanswered_plug_command_does_not_end_the_charge_in_the_list():
    # 2 December 2026: on since 8:09 PM, three ON commands in a row unanswered
    # at 4:59 AM (the network was down for 80 seconds), answered again at 5:01,
    # off at 6:55. Shown as two charges with a two-minute stop that never was.
    rows = [_tick(0, "off", reason="waiting"),
            _tick(600, "on", soc=53.0), _tick(900, "on", soc=53.2), _tick(31800, "on", soc=76.3),
            _tick(32040, "on", executed=False, soc=76.5), _tick(32080, "on", executed=False, soc=76.5),
            _tick(32100, "on", executed=False, soc=76.5),
            _tick(32190, "on", soc=76.5), _tick(38400, "on", soc=80.8),
            _tick(39360, "off", reason="AC not needed", soc=81.0)]
    events = ui_overview.activity(rows, TZ)
    assert [e["kind"] for e in events] == ["charge_end", "charge_start"]
    assert events[0]["detail"] == "646 minutes · 53% to 81%"
    assert ui_overview.shown_states(rows) == ["idle"] + ["charging"] * 8 + ["idle"]


def test_a_tick_that_sends_no_command_changes_nothing_in_the_list():
    rows = [_tick(0, "on"), _tick(300, "skip", executed=False, reason="awaiting fresh expansion-pack state"),
            _tick(600, "on"), _tick(900, "off", reason="waiting")]
    events = ui_overview.activity(rows, TZ)
    assert [e["kind"] for e in events] == ["charge_end"]
    assert events[0]["detail"].startswith("15 minutes")
    idle = [_tick(0, "off", reason="waiting"), _tick(300, "skip", executed=False), _tick(600, "off", reason="waiting")]
    assert ui_overview.activity(idle, TZ) == []


def test_the_list_follows_the_plug_not_the_plan_when_a_command_goes_unanswered():
    # The stop is not confirmed until the second attempt: the charge ends there.
    late_off = [_tick(0, "on", soc=50.0), _tick(300, "off", executed=False, reason="AC not needed", soc=51.0),
                _tick(600, "off", reason="AC not needed", soc=52.0)]
    events = ui_overview.activity(late_off, TZ)
    assert [(e["kind"], e["ts"]) for e in events] == [("charge_end", int(NOW) + 600)]
    assert events[0]["detail"] == "10 minutes · 50% to 52%"
    # The start is not confirmed until the second attempt: the charge starts there.
    late_on = [_tick(0, "off", reason="waiting"), _tick(300, "on", executed=False), _tick(600, "on")]
    assert [(e["kind"], e["ts"]) for e in ui_overview.activity(late_on, TZ)] == [("charge_start", int(NOW) + 600)]


def test_a_laundry_hold_and_a_mode_change_still_end_the_charge_at_once():
    hold = [_tick(0, "on"), _tick(30, "off", executed=False, reason="LG 240 V interlock: Dryer is ON"),
            _tick(600, "on", executed=False), _tick(900, "on")]
    assert ui_overview.shown_states(hold) == ["charging", "hold", "idle", "charging"]
    assert [e["kind"] for e in ui_overview.activity(hold, TZ)] == ["charge_start", "hold_end", "hold_start", "charge_end"]
    test_mode = [_tick(0, "on"), _tick(300, "on", executed=False, mode="test"), _tick(600, "on", executed=False)]
    assert ui_overview.shown_states(test_mode) == ["charging", "idle", "idle"]


def _page(rows, **snapshot):
    return ui_overview.build_overview(
        now=float(rows[-1]["decided_at"]) + 20, device_sn="SN", decision=_decision(**rows[-1]),
        snapshot=_snapshot(**snapshot), config=CONFIG, cost_plan=PLAN, tz_offset_seconds=TZ,
        day_start=DAY_START, decision_rows=rows)


def test_headline_and_widgets_keep_charging_through_an_unanswered_command():
    block = [{"start": NOW - 600, "end": NOW + 1500}]
    rows = [_tick(-600, "on"), _tick(-300, "on"), _tick(0, "on", executed=False)]
    page = _page(rows, planned_intervals=block)
    assert page["headline"]["title"] == "Charging from the grid at $0.25 until 3 PM."
    assert page["plan"]["charging_now"] is True and page["plan"]["charging_until_ts"] == NOW + 1500
    # The same latest decision with the plug last confirmed off is not a charge.
    idle = _page([_tick(-600, "off", reason="waiting"), _tick(0, "on", executed=False)], planned_intervals=block)
    assert idle["headline"]["state"] == "scheduled" and idle["plan"]["charging_now"] is False
    assert idle["plan"]["charging_until_ts"] is None        # a block holds "now", but nothing is charging


def test_an_unanswered_stop_says_so_instead_of_giving_a_reason_to_charge():
    # The plan has moved on (next charge at midnight) but the plug never got the OFF.
    for latest in (_tick(0, "off", executed=False, reason="waiting"),                         # no answer
                   _tick(0, "off", executed=False, reason="waiting", reported_is_on=True)):   # "still on"
        page = _page([_tick(-600, "on"), latest])
        assert page["headline"]["state"] == "charging" and page["headline"]["tone"] == "warn"
        assert page["headline"]["title"] == "Still charging: the plug has not confirmed the stop."
        assert page["plan"]["charging_now"] is True and page["plan"]["charging_until_ts"] is None
    # Past 3 PM the rate is dearer; the headline must not invent a purpose for it.
    late = [_tick(1500 - 600, "on"), _tick(1500 + 30, "off", executed=False, reason="waiting")]
    assert _page(late)["headline"]["title"] == "Still charging: the plug has not confirmed the stop."


def test_a_tick_that_decides_nothing_during_a_charge_keeps_the_plain_charging_headline():
    page = _page([_tick(-600, "on"), _tick(0, "skip", executed=False, reason="awaiting fresh main SOC")])
    assert page["plan"]["charging_now"] is True
    assert page["headline"]["title"] == "Charging from the grid at $0.25."
    assert page["headline"]["tone"] == "ok"


def test_headline_and_widgets_follow_the_latest_confirmed_command():
    stopped = _page([_tick(-900, "on"), _tick(-600, "on"), _tick(-300, "on"), _tick(0, "off", reason="waiting")])
    assert stopped["plan"]["charging_now"] is False and stopped["headline"]["state"] == "scheduled"
    assert stopped["plan"]["charging_until_ts"] is None
    block = [{"start": NOW - 60, "end": NOW + 1500}]
    started = _page([_tick(-900, "off", reason="waiting"), _tick(-600, "off", reason="waiting"),
                     _tick(-300, "off", reason="waiting"), _tick(0, "on")], planned_intervals=block)
    assert started["plan"]["charging_now"] is True and started["headline"]["state"] == "charging"
    assert started["plan"]["charging_until_ts"] == NOW + 1500


def test_a_laundry_hold_is_not_a_charge_on_the_widgets():
    lg = {"blocked_now": True, "appliances": []}
    page = _page([_tick(-600, "on"), _tick(0, "off", reason="LG 240 V interlock: Dryer is ON")], lg_protection=lg)
    assert page["headline"]["state"] == "hold" and page["plan"]["charging_now"] is False


def test_an_unanswered_on_outside_any_block_gives_no_end_time():
    page = _page([_tick(-600, "on"), _tick(0, "on", executed=False)])       # the plan's next block is at midnight
    assert page["plan"]["charging_now"] is True and page["plan"]["charging_until_ts"] is None
    assert page["headline"]["title"] == "Charging from the grid at $0.25."


def test_a_confirmed_on_just_ahead_of_its_block_still_gives_the_end_time():
    page = _page([_tick(0, "on")], planned_intervals=[{"start": NOW + 60, "end": NOW + 1500}])
    assert page["headline"]["title"] == "Charging from the grid at $0.25 until 3 PM."
    assert page["plan"]["charging_until_ts"] == NOW + 1500


def test_a_period_that_opens_on_an_unanswered_command_starts_idle():
    rows = [_tick(0, "on", executed=False), _tick(300, "on"), _tick(600, "off", reason="waiting")]
    assert ui_overview.shown_states(rows) == ["idle", "charging", "idle"]
    assert [(e["kind"], e["ts"]) for e in ui_overview.activity(rows, TZ)] == [
        ("charge_end", int(NOW) + 600), ("charge_start", int(NOW) + 300)]
    assert ui_overview.shown_states([_tick(0, "skip", executed=False)]) == ["idle"]
    off_mode = [_tick(0, "on"), _tick(300, "skip", executed=False, mode="off", reason="smart-charge disabled")]
    assert ui_overview.shown_states(off_mode) == ["charging", "idle"]


def test_the_plugs_own_answer_counts_when_it_is_the_opposite_of_the_command():
    # ON asked, the plug says it is off: that is not a charge, mid-run or at the start.
    refused = [_tick(0, "on"), _tick(300, "on", executed=False, reported_is_on=False), _tick(600, "on", executed=False)]
    assert ui_overview.shown_states(refused) == ["charging", "idle", "idle"]
    assert [e["kind"] for e in ui_overview.activity(refused, TZ)] == ["charge_end"]
    assert _page(refused[:2])["plan"]["charging_now"] is False
    # OFF asked, the plug says it is still on: the charge has not ended.
    stuck = [_tick(0, "on"), _tick(300, "off", executed=False, reason="waiting", reported_is_on=True),
             _tick(600, "off", reason="waiting")]
    assert ui_overview.shown_states(stuck) == ["charging", "charging", "idle"]
    # OFF asked while off, the plug says it is on (switched by hand): that is a charge.
    by_hand = [_tick(0, "off", reason="waiting"), _tick(300, "off", executed=False, reason="waiting", reported_is_on=True)]
    assert ui_overview.shown_states(by_hand) == ["idle", "charging"]


def test_a_laundry_hold_lasts_through_a_tick_that_decides_nothing():
    hold = "LG 240 V interlock: Dryer is ON"
    rows = [_tick(0, "off", reason=hold), _tick(300, "skip", executed=False, reason="awaiting fresh main SOC"),
            _tick(600, "off", reason=hold), _tick(900, "off", reason="waiting")]
    assert ui_overview.shown_states(rows) == ["hold", "hold", "hold", "idle"]
    assert [e["kind"] for e in ui_overview.activity(rows, TZ)] == ["hold_end"]
    # A plan made after the hold ends it, answered or not; the plug was off.
    after = [_tick(0, "off", reason=hold), _tick(300, "on", executed=False)]
    assert ui_overview.shown_states(after) == ["hold", "idle"]


def test_a_charge_under_way_before_the_listed_day_keeps_its_real_start():
    # Rows reach back before the day that is listed: the charge that began
    # there is measured from its start, and its start is not listed.
    rows = [_tick(-90000, "off", reason="waiting"), _tick(-87000, "on", soc=50.0), _tick(-86700, "on", soc=50.2),
            _tick(-80000, "on", soc=58.0), _tick(-60000, "off", reason="AC not needed", soc=81.0)]
    listed = ui_overview.activity(rows, TZ, since_ts=NOW - 86400)
    assert [(e["kind"], e["detail"]) for e in listed] == [("charge_end", "450 minutes · 50% to 81%")]
    # Counted from the first row of the day instead, it read 445 minutes from 50%.
    assert ui_overview.activity(rows[2:], TZ)[0]["detail"] == "445 minutes · 50% to 81%"
    page = ui_overview.build_overview(
        now=NOW, device_sn="SN", decision=_decision(**rows[-1]), snapshot=_snapshot(), config=CONFIG,
        cost_plan=PLAN, tz_offset_seconds=TZ, day_start=DAY_START, decision_rows=rows,
        activity_since=NOW - 86400)
    assert [e["kind"] for e in page["activity"]] == ["charge_end"]


def test_without_the_decision_log_the_latest_decision_alone_decides():
    on = _overview(decision=_decision(action="on", executed=True),
                   snapshot=_snapshot(planned_intervals=[{"start": NOW - 600, "end": NOW + 1500}]))
    assert on["plan"]["charging_now"] is True and on["headline"]["state"] == "charging"
    assert on["plan"]["charging_until_ts"] == NOW + 1500
    unanswered = _overview(decision=_decision(action="on", executed=False))
    assert unanswered["plan"]["charging_now"] is False and unanswered["headline"]["state"] == "scheduled"


def test_missing_decision_still_returns_a_page():
    out = ui_overview.build_overview(
        now=NOW, device_sn="SN", decision=None, snapshot=None, config={"mode": "off"},
        cost_plan={"type": "flat", "rate_per_kwh": 0.3}, tz_offset_seconds=TZ, day_start=DAY_START)
    assert out["headline"]["state"] == "manual"
    assert out["grid_today"] == {"kwh": 0.0, "cost": 0.0, "tiers": [{"rate": 0.3, "tier": "low", "kwh": 0.0, "cost": 0.0}]}
    assert len(out["rates"]) == 1


def test_charging_power_shown_is_the_learned_one_the_planner_used():
    snapshot = _snapshot()
    snapshot["config"] = {"max_charge_w": 972.0}
    assert _overview(snapshot=snapshot, config={**CONFIG, "max_charge_w": 1000})["config"]["max_charge_w"] == 972.0
    snapshot["config"] = {}
    assert _overview(snapshot=snapshot, config={**CONFIG, "max_charge_w": 1000})["config"]["max_charge_w"] == 1000


def test_a_charge_waiting_on_weak_sunlight_is_passed_to_the_page():
    snapshot = _snapshot()
    snapshot["charge_verification"] = {"status": "pending", "waiting_on": "weak_sunlight", "on_since": NOW - 600}
    assert _overview(snapshot=snapshot)["verification"] == {"status": "pending", "waiting_on": "weak_sunlight"}


# ---------- periodic full charge ----------
FULL = {"enabled": True, "every_months": 3, "last_full_ts": NOW - 90 * 86400, "due_ts": NOW - 3600,
        "due": True, "state": "charging", "starts_ts": NOW - 3600, "estimate_h": 9.5,
        "reason": "full charge: charging to 100%", "sun_ts": None, "failed_ts": None}


def test_a_running_full_charge_has_its_own_headline():
    block = [{"start": NOW - 3600, "end": NOW + 8 * 3600}]
    rows = [_decision(action="on", decided_at=int(NOW) - 3600)]
    out = _overview(decision=_decision(action="on"), snapshot=_snapshot(planned_intervals=block),
                    decision_rows=rows, full_charge=FULL)
    assert out["headline"]["title"] == "Charging to 100% to balance the packs."
    assert out["headline"]["state"] == "charging" and out["headline"]["tone"] == "ok"
    assert "Charging from the grid at $0.25" in out["headline"]["detail"]
    assert out["plan"]["full_charge"]["state"] == "charging"
    assert set(out["plan"]["full_charge"]) >= {"enabled", "every_months", "last_full_ts", "due_ts", "due",
                                               "state", "starts_ts", "estimate_h"}
    plain = _overview(decision=_decision(action="on"), snapshot=_snapshot(planned_intervals=block),
                      decision_rows=rows)
    assert plain["headline"]["title"] != out["headline"]["title"] and plain["plan"]["full_charge"] is None


def test_a_scheduled_full_charge_is_the_next_charge():
    start = MIDNIGHT - 2 * 3600
    snapshot = _snapshot(planned_intervals=[{"start": start, "end": SUNRISE}])
    out = _overview(snapshot=snapshot, full_charge={**FULL, "state": "scheduled", "starts_ts": start})
    assert out["headline"]["title"] == "Not charging. Charging to 100% starts at 10 PM."
    assert out["headline"]["detail"].startswith("One long charge so the packs balance, about 10 h.")


def test_waiting_for_the_sun_is_mentioned_under_the_headline():
    sun = MIDNIGHT + 13 * 3600                # Saturday 21 November, 1 PM local
    out = _overview(snapshot=_snapshot(planned_intervals=[]),
                    full_charge={**FULL, "state": "waiting_for_sun", "starts_ts": None, "sun_ts": sun})
    assert out["headline"]["detail"].endswith("Full charge due: waiting for the sun on Saturday.")


def test_full_charge_moments_join_the_activity_list():
    events = [{"ts": NOW - 3600, "kind": "battery_full", "title": "Battery full (100%)", "detail": ""},
              {"ts": NOW - 3 * 86400, "kind": "battery_full", "title": "Battery full (100%)", "detail": ""}]
    out = _overview(full_charge_events=events, activity_since=NOW - 86400)
    assert [e["title"] for e in out["activity"]].count("Battery full (100%)") == 1
    assert out["activity"][0]["ts"] == NOW - 3600


STUCK = {"since": NOW - 3600, "last_real_ts": NOW - 3600}


def test_a_stuck_cloud_comes_before_a_false_not_charging_warning():
    snapshot = _snapshot(charge_verification={"status": "not_charging"})
    decision = _decision(action="on")
    assert _overview(decision, snapshot)["headline"]["state"] == "not_charging"
    out = _overview(decision, snapshot, data_stuck=STUCK)
    assert out["headline"]["state"] == "data_stuck"
    assert out["headline"]["tone"] == "warn"
    assert out["headline"]["title"] == "Jackery's cloud is stuck. Last real reading 1:35 PM."
    assert "cable" not in out["headline"]["detail"]
    assert out["headline"]["detail"].startswith("The grid plug is on, but charging can't be confirmed from here.")
    assert out["verification"] == {"status": "telemetry_unavailable", "waiting_on": None}


def test_a_stuck_cloud_is_told_in_every_mode_and_without_a_known_time():
    out = _overview(config={**CONFIG, "mode": "off"}, data_stuck={"since": NOW - 900, "last_real_ts": None})
    assert out["headline"]["title"] == "Jackery's cloud is stuck."
    assert "grid plug" not in out["headline"]["detail"]


def test_an_older_reading_names_its_day():
    assert ui_overview.reading_time(NOW - 3600, NOW, TZ) == "1:35 PM"
    assert ui_overview.reading_time(NOW - 20 * 3600, NOW, TZ) == "Thu 6:35 PM"


# ---------- the manual hold ("Hold charging now") is not laundry ----------
MANUAL_REASON = "LG 240 V interlock: manual reservation keeps 240 V available"
# What lg_thinq.planning_context() saves while the switch is on: blocked, no
# appliance running, no finish time.
MANUAL_LG = {"blocked_now": True, "manual_hold": True, "reason": MANUAL_REASON,
             "expected_finish_ts": None, "charge_not_before_ts": None, "timing_uncertain": True,
             "soc_at_finish_pct": None, "appliances": [{"device_id": "d1", "activity": "off"}]}
AT_RISK = {"scheduled_sunrise_soc_pct": 0.0, "scheduled_min_soc_pct": 0.0, "reserve_soc_pct": 5.0,
           "plan_feasible": False, "warnings": ["Reserve 5% cannot be maintained by this plan"]}


def test_a_manual_hold_names_the_switch_and_where_to_turn_it_off():
    out = _overview(snapshot=_snapshot(lg_protection=MANUAL_LG, planned_intervals=[]),
                    appliance_aliases={"d1": "Dryer"})
    assert out["headline"] == {
        "state": "hold", "tone": "warn",
        "title": 'Grid charging is on hold: "Hold charging now" is on.',
        "detail": "Charging stays off until you turn that off in Rules & plugs."}
    assert out["laundry"]["blocked"] is True and out["laundry"]["manual_hold"] is True
    assert out["laundry"]["charge_not_before_ts"] is None


def test_a_manual_hold_with_the_reserve_at_risk_says_what_to_do_about_it():
    head = _overview(snapshot=_snapshot(lg_protection=MANUAL_LG, schedule_projection=AT_RISK,
                                        planned_intervals=[]))["headline"]
    assert head == {
        "state": "hold", "tone": "alert",
        "title": 'Grid charging is on hold: "Hold charging now" is on.',
        "detail": ("The battery is on course to fall below the 5% reserve while it stays on. "
                   "Turn it off in Rules & plugs, or reduce other loads.")}
    for wrong in ("laundry", "appliance", "runs"):
        assert wrong not in head["title"] + head["detail"]


def test_a_manual_hold_is_named_even_while_an_appliance_also_runs():
    lg = {**MANUAL_LG, "appliances": [{"device_id": "d1", "activity": "active"}]}
    head = _overview(snapshot=_snapshot(lg_protection=lg), appliance_aliases={"d1": "Dryer"})["headline"]
    assert head["title"] == 'Grid charging is on hold: "Hold charging now" is on.'


def test_an_appliance_hold_reads_as_before_with_the_flag_off():
    # The same two holds as the tests near the top, with the flag a new
    # planning context carries: an appliance is running, so it is false.
    lg = {"blocked_now": True, "manual_hold": False, "expected_finish_ts": NOW + 1800,
          "charge_not_before_ts": NOW + 2100, "soc_at_finish_pct": 8.5,
          "appliances": [{"device_id": "d1", "activity": "active"}, {"device_id": "w1", "activity": "off"}]}
    proj = {"scheduled_sunrise_soc_pct": 50.4, "scheduled_min_soc_pct": 8.3, "reserve_soc_pct": 10.0,
            "plan_feasible": False, "warnings": ["Reserve 10% cannot be maintained by this plan"]}
    out = _overview(snapshot=_snapshot(lg_protection=lg, schedule_projection=proj),
                    appliance_aliases={"d1": "Dryer", "w1": "Washer"})
    assert out["headline"] == {
        "state": "hold", "tone": "alert",
        "title": "Grid charging is on hold while the dryer runs.",
        "detail": ("Expected to finish around 3:05 PM; charging can resume at 3:10 PM. "
                   "The battery should be at about 8% by then. That is below the 10% reserve.")}
    assert out["laundry"] == {"enabled": True, "blocked": True, "manual_hold": False, "names": "the dryer",
                              "expected_finish_ts": NOW + 1800, "charge_not_before_ts": NOW + 2100,
                              "monitoring_degraded": False}
    untimed = {"blocked_now": True, "manual_hold": False, "expected_finish_ts": None,
               "charge_not_before_ts": None, "appliances": [{"device_id": "d1", "activity": "active"}]}
    head = _overview(snapshot=_snapshot(lg_protection=untimed, schedule_projection=proj, planned_intervals=[]),
                     appliance_aliases={"d1": "Dryer"})["headline"]
    assert head == {
        "state": "hold", "tone": "alert",
        "title": "Grid charging is on hold while the dryer runs.",
        "detail": ("The battery is on course to fall below the 10% reserve before charging "
                   "can resume. Pause the appliance or reduce other loads.")}
    calm = _overview(snapshot=_snapshot(lg_protection=untimed), appliance_aliases={"d1": "Dryer"})["headline"]
    assert calm == {"state": "hold", "tone": "warn",
                    "title": "Grid charging is on hold while the dryer runs.", "detail": ""}


def test_no_hold_has_no_manual_flag():
    assert _overview()["laundry"]["manual_hold"] is False
    # A context saved while the switch was on but nothing is blocked any more.
    stale = {"blocked_now": False, "manual_hold": True, "appliances": []}
    out = _overview(snapshot=_snapshot(lg_protection=stale))
    assert out["laundry"]["manual_hold"] is False and out["headline"]["state"] == "scheduled"


def test_the_list_words_a_manual_hold_as_the_switch_not_as_laundry():
    def held(offset):
        return _tick(offset, "off", reason=MANUAL_REASON, manual_hold=True)
    rows = [_tick(0, "off", reason="waiting"), held(300),
            _tick(600, "skip", executed=False, reason="awaiting fresh main SOC"),   # keeps the hold
            held(900), _tick(11100, "off", reason="waiting")]
    assert ui_overview.shown_states(rows) == ["idle", "hold", "hold", "hold", "idle"]
    ended, started = ui_overview.activity(rows, TZ)
    assert started == {"ts": int(NOW) + 300, "kind": "hold_start",
                       "title": 'Charging held: "Hold charging now" is on',
                       "detail": "The plug stays off until you turn that off in Rules & plugs."}
    assert ended == {"ts": int(NOW) + 11100, "kind": "hold_end", "title": '"Hold charging now" ended',
                     "detail": "Grid charging allowed again after 180 minutes on hold."}


def test_the_list_words_a_laundry_hold_as_before():
    dryer = "LG 240 V interlock: Dryer is ON / not confirmed OFF"
    rows = [_tick(0, "off", reason="waiting"), _tick(300, "off", reason=dryer, manual_hold=False),
            _tick(600, "off", reason=dryer), _tick(11100, "off", reason="waiting")]
    ended, started = ui_overview.activity(rows, TZ)
    assert started == {"ts": int(NOW) + 300, "kind": "hold_start", "title": "Charging held for laundry",
                       "detail": "The plug stays off while the washer or dryer runs."}
    assert ended == {"ts": int(NOW) + 11100, "kind": "hold_end", "title": "Laundry finished",
                     "detail": "Grid charging allowed again after 180 minutes on hold."}


def test_a_hold_that_changes_hands_ends_as_what_it_was_last():
    dryer = "LG 240 V interlock: Dryer is ON / not confirmed OFF"
    # The dryer starts it, the switch is turned on meanwhile and off again
    # after the dryer has finished: one hold, begun by laundry, ended by hand.
    rows = [_tick(0, "off", reason="waiting"), _tick(300, "off", reason=dryer, manual_hold=False),
            _tick(600, "off", reason=MANUAL_REASON, manual_hold=True), _tick(900, "off", reason="waiting")]
    assert [e["title"] for e in ui_overview.activity(rows, TZ)] == [
        '"Hold charging now" ended', "Charging held for laundry"]
    # The other way round: the switch goes off while the dryer still runs.
    rows = [_tick(0, "off", reason="waiting"), _tick(300, "off", reason=MANUAL_REASON, manual_hold=True),
            _tick(600, "off", reason=dryer, manual_hold=False), _tick(900, "off", reason="waiting")]
    assert [e["title"] for e in ui_overview.activity(rows, TZ)] == [
        "Laundry finished", 'Charging held: "Hold charging now" is on']


def test_the_switch_and_page_are_named_as_the_dashboard_names_them():
    import html
    import re
    from pathlib import Path
    web = Path(__file__).resolve().parent.parent / "web"
    assert f"label: '{ui_overview.MANUAL_HOLD_SWITCH}'" in (web / "v2_rules.js").read_text(encoding="utf-8")
    shell = (web / "v2.html").read_text(encoding="utf-8")
    # The menu entry (its full-width label) and the page's own heading.
    entry = re.search(r'data-page="rules">.*?<span>(.*?)</span></a>', shell, re.S).group(1)
    assert html.unescape(re.sub(r"<[^>]+>", "", entry)) == ui_overview.RULES_PAGE
    assert f"<h1>{html.escape(ui_overview.RULES_PAGE)}</h1>" in shell
