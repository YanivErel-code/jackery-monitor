"""Alert rules, the send-once state machine, config validation and the Live Activity plan."""

from __future__ import annotations

import pytest

import alerts


@pytest.fixture()
def config(isolated_data):
    return alerts.default_config()


def _facts(**over):
    facts = {"soc_pct": 60, "connection": "connected",
             "headline": {"state": "solar_enough", "tone": "ok", "title": "No grid charging needed.", "detail": ""},
             "laundry": {"blocked": False}, "watchdog": None, "backup_last_run": None}
    facts.update(over)
    return facts


def test_nothing_to_report_when_all_is_well(config):
    assert alerts.conditions(_facts(), config) == {}


def test_low_battery_fires_at_threshold_and_names_the_level(config):
    found = alerts.conditions(_facts(soc_pct=20), config)
    assert list(found) == ["low_battery"]
    assert "20%" in found["low_battery"].message and found["low_battery"].priority == "high"
    assert alerts.conditions(_facts(soc_pct=21), config) == {}


def test_low_battery_stays_on_until_recovered_by_a_margin(config):
    assert "low_battery" in alerts.conditions(_facts(soc_pct=23), config, {"low_battery"})
    assert alerts.conditions(_facts(soc_pct=25), config, {"low_battery"}) == {}


def test_missing_battery_level_is_not_low(config):
    assert alerts.conditions(_facts(soc_pct=None), config) == {}


@pytest.mark.parametrize("headline, rule", [
    ({"state": "not_charging", "tone": "alert", "title": "The plug is on but the battery isn't charging.",
      "detail": "Check the charger cable."}, "charge_failed"),
    ({"state": "hold", "tone": "alert", "title": "Grid charging is on hold while the dryer runs.",
      "detail": "On course to fall below the 10% reserve."}, "reserve_risk"),
    ({"state": "scheduled", "tone": "alert", "title": "Not charging.", "detail": "The plan cannot keep the reserve."},
     "reserve_risk"),
])
def test_headline_alerts_reuse_the_dashboard_wording(config, headline, rule):
    found = alerts.conditions(_facts(headline=headline, laundry={"blocked": False}), config)
    assert list(found) == [rule]
    assert headline["title"] in found[rule].message and headline["detail"] in found[rule].message


def test_a_warning_tone_is_not_an_alert(config):
    headline = {"state": "charging_peak", "tone": "warn", "title": "Charging at peak.", "detail": ""}
    assert alerts.conditions(_facts(headline=headline), config) == {}


def test_inverter_trip_is_urgent(config):
    found = alerts.conditions(_facts(watchdog={"hw_trip_active": True, "error_message": None}), config)
    assert found["inverter_trip"].priority == "urgent"
    found = alerts.conditions(_facts(watchdog={"hw_trip_active": False, "error_message": "Gave up after 3 tries"}), config)
    assert found["inverter_trip"].message == "Gave up after 3 tries"
    assert alerts.conditions(_facts(watchdog={"hw_trip_active": False, "error_message": None}), config) == {}


def test_laundry_hold_and_offline_wait_for_their_delay(config):
    found = alerts.conditions(_facts(laundry={"blocked": True}, connection="error"), config)
    assert found["laundry_hold"].delay_s == 120 * 60 and "2 hours" in found["laundry_hold"].title
    assert found["offline"].delay_s == 15 * 60 and "15 minutes" in found["offline"].message


def test_backup_failure_carries_the_run_as_its_key(config):
    found = alerts.conditions(_facts(backup_last_run={"ok": False, "ts": 111, "error": "smb_failed: timeout"}), config)
    assert found["backup_failed"].key == "111" and "smb_failed" in found["backup_failed"].message
    assert alerts.conditions(_facts(backup_last_run={"ok": True, "ts": 112}), config) == {}


def test_a_disabled_rule_never_fires(config):
    config["rules"]["low_battery"]["enabled"] = False
    assert alerts.conditions(_facts(soc_pct=5), config) == {}


# ---- step(): send once, re-arm when cleared ----

def _alert(rule="low_battery", delay_s=0.0, key=""):
    return alerts.Alert(rule, "t", "m", delay_s=delay_s, key=key)


def test_step_sends_once_then_stays_quiet_then_rearms():
    memory: dict = {}
    assert [a.rule for a in alerts.step(memory, {"low_battery": _alert()}, 100)] == ["low_battery"]
    assert alerts.step(memory, {"low_battery": _alert()}, 160) == []
    assert alerts.active_rules(memory) == {"low_battery"}
    assert alerts.step(memory, {}, 220) == [] and alerts.active_rules(memory) == set()
    rearmed = 220 + alerts.REARM_AFTER_CLEAR_S
    assert alerts.step(memory, {}, rearmed - 1) == [] and memory     # still inside the quiet half hour
    assert alerts.step(memory, {}, rearmed) == [] and memory == {}
    assert len(alerts.step(memory, {"low_battery": _alert()}, rearmed + 60)) == 1


def _minutes(memory, pattern, alert, start=0):
    """Run step() once a minute, as the server does. `pattern` says for
    each minute whether the condition holds; returns the minutes it sent."""
    sent = []
    for minute, on in enumerate(pattern):
        now = start + minute * 60
        if alerts.step(memory, {alert.rule: alert} if on else {}, now):
            sent.append(minute)
    return sent


def test_a_condition_that_comes_and_goes_sends_one_alert():
    memory: dict = {}
    one_in_eleven = ([True] + [False] * 10) * 6             # the evening of the dryer
    assert _minutes(memory, one_in_eleven, _alert()) == [0]
    assert alerts.step(memory, {"low_battery": _alert()}, 66 * 60) == []
    assert alerts.active_rules(memory) == {"low_battery"}    # the same episode, on again


def test_the_quiet_time_is_half_an_hour_of_staying_clear():
    def clear_for(minutes):
        return [True] + [False] * minutes + [True]

    assert _minutes({}, clear_for(30), _alert()) == [0]      # 29 minutes after it was first seen clear
    assert _minutes({}, clear_for(31), _alert()) == [0, 32]
    # Coming back restarts the count: 20 clear, a blip, 20 clear is not 30.
    assert _minutes({}, [True] + [False] * 20 + [True] + [False] * 20 + [True], _alert()) == [0]


def test_a_condition_that_comes_back_to_stay_is_reported_once_more():
    """The cable is reseated, charging resumes, and twenty minutes later
    it fails again for good: that is news, half an hour after it returns."""
    pattern = [True] * 30 + [False] * 20 + [True] * 180
    assert _minutes({}, pattern, _alert("charge_failed")) == [0, 80]
    # On for twelve minutes, off for three, all evening: still one alert.
    assert _minutes({}, ([True] * 12 + [False] * 3) * 12, _alert("charge_failed")) == [0]
    # A rule with a longer wait of its own uses that.
    held = _alert("laundry_hold", delay_s=120 * 60)
    assert _minutes({}, [True] * 125 + [False] * 5 + [True] * 150, held) == [120, 250]


def test_other_rules_stay_quiet_when_they_come_back_ten_minutes_later(config):
    offline = _facts(connection="error")
    memory: dict = {}
    sent = []
    for minute in range(60):
        facts = _facts() if 20 <= minute < 30 else offline
        current = alerts.conditions(facts, config, alerts.active_rules(memory))
        sent += [(minute, a.rule) for a in alerts.step(memory, current, minute * 60)]
    assert sent == [(15, "offline")]


def test_a_clock_set_back_does_not_stretch_the_waits():
    memory: dict = {}
    assert len(alerts.step(memory, {"low_battery": _alert()}, 50_000)) == 1
    assert alerts.step(memory, {}, 50_060) == []
    back = 50_060 - 6 * 3600                                 # the clock is corrected six hours back
    assert _minutes(memory, [False] * 31, _alert(), start=back) == [] and memory == {}
    held = {"offline": _alert("offline", delay_s=900)}
    assert alerts.step(memory, held, 90_000) == []
    assert alerts.step(memory, held, 90_000 - 3600) == []
    assert len(alerts.step(memory, held, 90_000 - 3600 + 900)) == 1


def test_every_inverter_trip_is_reported(config):
    """The AC output going off again ten minutes after it came back is a
    second outage, not the same alert."""
    tripped = _facts(watchdog={"hw_trip_active": True, "error_message": None})
    memory: dict = {}

    def tick(now, facts):
        return [a.rule for a in alerts.step(memory, alerts.conditions(facts, config, alerts.active_rules(memory)), now)]

    assert tick(0, tripped) == ["inverter_trip"]
    assert tick(60, tripped) == []
    assert tick(120, _facts()) == [] and memory == {}
    assert tick(720, tripped) == ["inverter_trip"]


def test_a_new_key_alerts_even_inside_the_quiet_half_hour():
    memory: dict = {}
    assert len(alerts.step(memory, {"backup_failed": _alert("backup_failed", key="1")}, 0)) == 1
    assert alerts.step(memory, {}, 60) == []
    assert len(alerts.step(memory, {"backup_failed": _alert("backup_failed", key="2")}, 120)) == 1


def test_the_quiet_half_hour_survives_a_restart(isolated_data):
    state = alerts.load_state()
    alerts.step(state["memory"], {"low_battery": _alert()}, 100)
    alerts.step(state["memory"], {}, 160)
    alerts.save_state(state)
    again = alerts.load_state()
    assert alerts.step(again["memory"], {"low_battery": _alert()}, 220) == []
    assert alerts.active_rules(again["memory"]) == {"low_battery"}


@pytest.mark.parametrize("state", ["hold", "scheduled", "solar_enough"])
def test_a_brief_reserve_risk_is_not_worth_an_alert(config, state):
    """One reading in eleven says the reserve is at risk (a dryer adding
    time to its cycle did this six times in an hour): nothing is sent.
    Nor for four minutes of it. A risk that stays is reported once, after
    five minutes."""
    risk = {"state": state, "tone": "alert", "title": "Not charging.", "detail": "The plan cannot keep the reserve."}
    memory: dict = {}

    def tick(now, headline):
        current = alerts.conditions(_facts(headline=headline), config, alerts.active_rules(memory))
        return [(now, alert.rule) for alert in alerts.step(memory, current, now)]

    sent = []
    for now in range(0, 6 * 660, 60):
        sent += tick(now, risk if now % 660 == 0 else {**risk, "tone": "warn"})
    for now in range(4000, 4000 + 600, 60):                  # four minutes of risk, then none
        sent += tick(now, risk if now < 4000 + 240 else {**risk, "tone": "warn"})
    assert sent == []
    for now in range(5000, 5000 + 1800, 60):
        sent += tick(now, risk)
    assert sent == [(5000 + 5 * 60, "reserve_risk")]


# ---- config ----

def test_config_defaults_then_merges_and_persists(isolated_data):
    assert alerts.get_config()["enabled"] is False and alerts.get_config()["live_activity"] is True
    assert alerts.get_config()["live_solar"] is True
    assert alerts.set_config({"live_solar": False})["live_solar"] is False and alerts.get_config()["live_solar"] is False
    saved = alerts.set_config({"enabled": True, "live_activity": False,
                               "rules": {"low_battery": {"threshold_pct": "30"}, "offline": {"enabled": False}}})
    assert saved["rules"]["low_battery"] == {"enabled": True, "threshold_pct": 30}
    again = alerts.get_config()
    assert again["enabled"] and again["live_activity"] is False
    assert again["rules"]["offline"]["enabled"] is False and again["rules"]["laundry_hold"]["after_min"] == 120


@pytest.mark.parametrize("patch", [
    {"rules": {"low_battery": {"threshold_pct": 0}}},
    {"rules": {"low_battery": {"threshold_pct": "lots"}}},
    {"rules": {"nonsense": {"enabled": True}}},
])
def test_config_rejects_what_would_not_work(isolated_data, patch):
    with pytest.raises(ValueError):
        alerts.set_config(patch)
    assert alerts.get_config() == alerts.default_config()


def test_an_undelivered_alert_is_tried_again_and_logged_once():
    state = {"memory": {}, "recent": []}
    current = {"low_battery": _alert()}
    for now in (100, 160, 220):
        (alert,) = alerts.step(state["memory"], current, now)
        alerts.record(state, alert, now, "Could not reach Apple: ConnectError")
        alerts.undelivered(state["memory"], alert)
    assert len(state["recent"]) == 1 and state["recent"][0]["ts"] == 220
    (alert,) = alerts.step(state["memory"], current, 280)
    alerts.record(state, alert, 280, None)
    assert [r["delivered"] for r in state["recent"]] == [True, False]
    assert alerts.step(state["memory"], current, 340) == []


# ---- Live Activity ----

def _summary(state="charging", soc=41.6, until=5000.0, grid=1200, title="Charging from the grid at $0.25 until 3 PM."):
    return {"battery": {"soc_pct": soc}, "power": {"grid_w": grid, "solar_w": 0, "output_w": 430.4},
            "headline": {"state": state, "tone": "ok", "title": title}, "until_ts": until}


def test_live_content_only_exists_while_something_is_going_on():
    content = alerts.live_content(_summary())
    assert content == {"socPct": 42, "state": "charging", "status": "Charging",
                       "title": "Charging from the grid at $0.25 until 3 PM.", "tone": "ok",
                       "gridW": 1200, "solarW": 0, "outputW": 430, "untilTs": 5000.0}
    assert alerts.live_content(_summary(state="hold"))["status"] == "Grid charging on hold"
    assert alerts.live_content(_summary(state="scheduled")) is None
    assert alerts.live_content({"battery": {}, "power": {}, "headline": None}) is None


@pytest.mark.parametrize("soc, shown", [(26.5, 27), (27.5, 28), (26.49, 26), (0.5, 1), (None, 0)])
def test_live_content_rounds_halves_up_like_the_dashboard(soc, shown):
    assert alerts.live_content(_summary(soc=soc))["socPct"] == shown


def _sunny(solar=2600, home=430.4, soc=59.0, to_full=3.2, state="solar_enough"):
    return {"battery": {"soc_pct": soc, "time_to_full_h": to_full},
            "power": {"grid_w": 0, "solar_w": solar, "output_w": home},
            "headline": {"state": state, "tone": "warn", "title": "Not charging. Next charge starts at 12 AM."},
            "until_ts": 5000.0}


def test_live_content_covers_charging_from_solar():
    assert alerts.live_content(_sunny()) == {
        "socPct": 59, "state": "solar", "status": "Charging from solar", "title": "Full in about 3 h at this rate.",
        "tone": "ok", "gridW": 0, "solarW": 2600, "outputW": 430, "untilTs": None}
    assert alerts.live_content(_sunny(to_full=0.4))["title"] == "Full in under an hour at this rate."
    assert alerts.live_content(_sunny(to_full=None))["title"] == "The battery is gaining from solar."
    # solar that does not cover the home, or a full battery, is not charging
    assert alerts.live_content(_sunny(solar=300, home=900))["status"] == "Running on solar"
    assert alerts.live_content(_sunny(soc=100))["title"] == "The battery is full; solar is running the home."
    # panels not producing, or the option switched off: no card
    assert alerts.live_content(_sunny(solar=99)) is None
    assert alerts.live_content(_sunny(), solar=False) is None
    # grid charging and a hold keep their own card while the sun is out
    assert alerts.live_content(_sunny(state="hold"))["status"] == "Grid charging on hold"
    # the closing state never claims solar is still charging
    assert alerts.live_content(_sunny(), final=True)["status"] == "Charging finished"


def test_solar_power_changes_are_pushed_less_often():
    memory: dict = {}
    assert alerts.live_step(memory, alerts.live_content(_sunny()), 0) == "start"
    assert alerts.live_step(memory, alerts.live_content(_sunny(solar=1500)), 180) is None
    assert alerts.live_step(memory, alerts.live_content(_sunny(solar=1500)), 300) == "update"
    # going from solar to grid charging changes the same card at once
    assert alerts.live_step(memory, alerts.live_content(_summary()), 310) == "update"


def test_a_card_is_replaced_before_ios_ends_it_at_eight_hours():
    memory: dict = {}
    sunny = alerts.live_content(_sunny())
    assert alerts.live_step(memory, sunny, 0) == "start"
    assert alerts.live_step(memory, sunny, alerts.LIVE_MAX_AGE_S - 60) == "update"
    assert alerts.live_step(memory, sunny, alerts.LIVE_MAX_AGE_S) == "rotate"
    assert memory["card_ts"] == alerts.LIVE_MAX_AGE_S and memory["started_ts"] == 0
    assert alerts.live_step(memory, sunny, alerts.LIVE_MAX_AGE_S + 60) is None
    # a session that resumes on a card that old gets a new card instead
    later = 2 * alerts.LIVE_MAX_AGE_S
    assert alerts.live_step(memory, None, later - 300) == "finish"
    assert alerts.live_step(memory, sunny, later) == "rotate" and "ended_ts" not in memory


def test_live_content_for_an_ending_activity_says_so():
    final = alerts.live_content(_summary(state="scheduled", title="Not charging. Next charge starts at 12 AM."), final=True)
    assert final["status"] == "Charging finished" and final["untilTs"] is None and final["socPct"] == 42


def test_live_step_starts_updates_on_change_refreshes_and_ends():
    memory: dict = {}
    first = alerts.live_content(_summary())
    assert alerts.live_step(memory, None, 0) is None
    assert alerts.live_step(memory, first, 0) == "start"
    assert alerts.live_step(memory, first, 60) is None
    # a wobble in the power readings is not worth a push...
    assert alerts.live_step(memory, alerts.live_content(_summary(grid=1160)), 120) is None
    # ...but it rides along on the periodic refresh
    assert alerts.live_step(memory, alerts.live_content(_summary(grid=1160)), 600) == "update"
    assert memory["content"]["gridW"] == 1160
    # a real change in the flow redraws the card, but not more than every two minutes
    assert alerts.live_step(memory, alerts.live_content(_summary(grid=900)), 660) is None
    assert alerts.live_step(memory, alerts.live_content(_summary(grid=900)), 720) == "update"
    assert alerts.live_step(memory, alerts.live_content(_summary(grid=0)), 840) == "update"       # stopped
    assert alerts.live_step(memory, alerts.live_content(_summary(grid=0)), 960) is None
    assert alerts.live_step(memory, alerts.live_content(_summary(grid=20)), 965) == "update"      # started
    assert alerts.live_step(memory, alerts.live_content(_summary()), 1090) == "update"
    # a new level or status goes out at once
    assert alerts.live_step(memory, alerts.live_content(_summary(soc=43.2)), 1100) == "update"
    assert alerts.live_step(memory, alerts.live_content(_summary(soc=43.2, state="charging_peak")), 1105) == "update"
    # charging stops: the card shows the final state, and is ended later
    assert alerts.live_step(memory, None, 1110) == "finish"
    assert alerts.live_step(memory, None, 1170) is None
    assert alerts.live_step(memory, None, 1110 + alerts.LIVE_LINGER_S) == "end" and memory == {}
    assert alerts.live_step(memory, None, 1110 + alerts.LIVE_LINGER_S + 60) is None


def test_an_end_time_that_moves_by_seconds_is_not_worth_a_push():
    """During a laundry hold the time charging can resume wobbles with each
    appliance reading. That pushed the card almost every minute."""
    def hold(until):
        return alerts.live_content(_summary(state="hold", grid=0, until=until))

    memory: dict = {}
    assert alerts.live_step(memory, hold(5000.0), 0) == "start"
    pushes = [alerts.live_step(memory, hold(5000.0 + wobble), 60 * (minute + 1))
              for minute, wobble in enumerate([29, -31, 12, 58, -44, 3, 90, -90])]
    assert pushes == [None] * 8
    # A real move goes out at once, and so does the time appearing or going away.
    assert alerts.live_step(memory, hold(5000.0 + 91), 540) == "update"
    assert alerts.live_step(memory, hold(5000.0 + 91 + 900), 545) == "update"       # the dryer added time
    assert alerts.live_step(memory, hold(None), 550) == "update"
    assert alerts.live_step(memory, hold(None), 555) is None
    assert alerts.live_step(memory, hold(7000.0), 560) == "update"
    # Small moves cannot add up unseen: they are measured from what was last sent.
    assert alerts.live_step(memory, hold(7060.0), 620) is None
    assert alerts.live_step(memory, hold(7120.0), 680) == "update"


def test_a_hold_that_turns_into_a_risk_changes_colour_at_once():
    """Same status, same wording, end time wobbling by seconds: only the
    tone says the reserve is now at risk."""
    def hold(tone, until):
        summary = _summary(state="hold", grid=0, until=until)
        summary["headline"]["tone"] = tone
        return alerts.live_content(summary)

    memory: dict = {}
    assert alerts.live_step(memory, hold("warn", 5000.0), 0) == "start"
    assert alerts.live_step(memory, hold("warn", 5020.0), 60) is None
    assert alerts.live_step(memory, hold("alert", 5031.0), 120) == "update"
    assert memory["content"]["tone"] == "alert"
    assert alerts.live_step(memory, hold("alert", 5012.0), 180) is None


def test_a_session_that_begins_while_the_finished_card_lingers_reuses_it():
    """Charging stops and the washer starts a hold five minutes later, or
    the dryer drops out for half a minute: one card throughout, never an
    ended one beside a new one."""
    memory: dict = {}
    assert alerts.live_step(memory, alerts.live_content(_summary()), 0) == "start"
    assert alerts.live_step(memory, None, 600) == "finish"
    hold = alerts.live_content(_summary(state="hold"))
    assert alerts.live_step(memory, hold, 900) == "resume"
    assert memory["started_ts"] == 900 and "ended_ts" not in memory
    assert alerts.live_step(memory, hold, 960) is None
    # the linger is counted from the latest stop, not the first
    assert alerts.live_step(memory, None, 1000) == "finish"
    assert alerts.live_step(memory, None, 600 + alerts.LIVE_LINGER_S) is None
    assert alerts.live_step(memory, None, 1000 + alerts.LIVE_LINGER_S) == "end"
    assert alerts.live_step(memory, hold, 1000 + alerts.LIVE_LINGER_S + 60) == "start"


# ---- widgets ----

def test_widget_step_pushes_status_at_once_and_level_sparingly():
    memory: dict = {}
    assert alerts.widget_step(memory, _summary(state="scheduled", soc=50), 0) is False      # first look
    assert alerts.widget_step(memory, _summary(state="scheduled", soc=50.2), 60) is False   # nothing changed
    assert alerts.widget_step(memory, _summary(state="charging", soc=50.2), 120) is True    # status: at once
    assert alerts.widget_step(memory, _summary(state="charging", soc=51), 180) is False     # level: too soon
    assert alerts.widget_step(memory, _summary(state="charging", soc=53), 120 + 15 * 60) is True
    assert memory["shown"] == {"state": "charging", "soc": 53}
    assert alerts.widget_step(memory, _summary(state="hold", soc=53), 130 + 15 * 60) is True


# ---- tap target and silent delivery ----

def test_each_alert_names_the_page_a_tap_opens(config):
    found = alerts.conditions(_facts(
        soc_pct=5, connection="error", laundry={"blocked": True},
        watchdog={"hw_trip_active": True}, backup_last_run={"ok": False, "ts": 1, "error": "x"},
        headline={"state": "not_charging", "tone": "alert", "title": "t", "detail": "d"}), config)
    assert {name: a.page for name, a in found.items()} == {
        "low_battery": "live", "charge_failed": "charging", "inverter_trip": "live",
        "laundry_hold": "charging", "offline": "live", "backup_failed": "settings"}
    assert found["backup_failed"].priority == "low"            # can wait until morning
    assert {a.priority for n, a in found.items() if n != "backup_failed"} <= {"default", "high", "urgent"}


# ---- morning summary ----

DAY = 86400


def test_daily_summary_fires_once_a_day_at_the_chosen_local_hour(config):
    config["daily_summary"] = {"enabled": True, "hour": 7}
    tz = -8 * 3600
    local = lambda day, hour, minute=0: day * DAY + hour * 3600 + minute * 60 - tz   # noqa: E731
    memory: dict = {}
    assert alerts.daily_summary_due(memory, config, local(100, 6, 30), tz) is False    # just switched on
    assert alerts.daily_summary_due(memory, config, local(100, 6, 59), tz) is False
    assert alerts.daily_summary_due(memory, config, local(100, 7, 0), tz) is True
    assert alerts.daily_summary_due(memory, config, local(100, 7, 1), tz) is False
    assert alerts.daily_summary_due(memory, config, local(100, 23, 0), tz) is False
    assert alerts.daily_summary_due(memory, config, local(101, 6, 0), tz) is False
    assert alerts.daily_summary_due(memory, config, local(101, 9, 15), tz) is True     # monitor was down at 7


def test_daily_summary_switched_on_after_the_hour_waits_for_tomorrow(config):
    config["daily_summary"] = {"enabled": True, "hour": 7}
    memory: dict = {}
    assert alerts.daily_summary_due(memory, config, 100 * DAY + 8 * 3600, 0) is False
    assert alerts.daily_summary_due(memory, config, 100 * DAY + 20 * 3600, 0) is False
    assert alerts.daily_summary_due(memory, config, 101 * DAY + 7 * 3600, 0) is True
    config["daily_summary"]["enabled"] = False
    assert alerts.daily_summary_due(memory, config, 102 * DAY + 7 * 3600, 0) is False and memory == {}


def test_daily_summary_wording():
    alert = alerts.daily_summary_alert(soc_pct=49.5, solar_today_kwh=10.94, grid_yesterday={"kwh": 7.62, "cost": 2.05})
    assert alert.title == "Jackery this morning" and alert.page == "live"
    assert alert.message == "Battery at 50%. Solar expected today: 10.9 kWh. Yesterday's grid power: 7.6 kWh, $2.05."
    quiet = alerts.daily_summary_alert(soc_pct=80, solar_today_kwh=None, grid_yesterday={"kwh": 0, "cost": 0})
    assert quiet.message == "Battery at 80%. No grid power was bought yesterday."
    assert alerts.daily_summary_alert(soc_pct=None, solar_today_kwh=None, grid_yesterday=None).message == "No data yet."


def test_daily_summary_config_is_validated(isolated_data):
    assert alerts.get_config()["daily_summary"] == {"enabled": False, "hour": 7}
    assert alerts.set_config({"daily_summary": {"enabled": True, "hour": "6"}})["daily_summary"] == {"enabled": True, "hour": 6}
    for bad in (24, -1, "noon"):
        with pytest.raises(ValueError):
            alerts.set_config({"daily_summary": {"hour": bad}})
    assert alerts.get_config()["daily_summary"] == {"enabled": True, "hour": 6}



def test_forecast_drift_alerts_quietly_once_per_episode():
    config = alerts.default_config()
    facts = {"forecast_health": {"status": "drifting", "direction": "high",
                                 "message": "Over the last 7 days the morning forecast has been about 12 points too high."}}
    found = alerts.conditions(facts, config)["forecast_drift"]
    assert (found.title, found.priority, found.page, found.key) == (
        "Forecast running too high", "low", "history", "")
    assert "forecast_drift" not in alerts.conditions({"forecast_health": {"status": "ok"}}, config)


# ---- periodic full charge ----

def test_full_charge_done_is_a_quiet_alert_once_per_full_charge(config):
    full = {"enabled": True, "state": "idle", "done_ts": 1_800_000_000}
    found = alerts.conditions(_facts(full_charge=full), config)
    assert list(found) == ["full_charge_done"]
    assert found["full_charge_done"].priority == "low" and found["full_charge_done"].key == "1800000000"
    assert found["full_charge_done"].title == "Full charge done"
    memory = {}
    assert [a.rule for a in alerts.step(memory, found, 0)] == ["full_charge_done"]
    assert alerts.step(memory, alerts.conditions(_facts(full_charge=full), config), 60) == []
    later = {**full, "done_ts": 1_808_000_000}
    assert [a.rule for a in alerts.step(memory, alerts.conditions(_facts(full_charge=later), config), 120)] == [
        "full_charge_done"]
    assert alerts.conditions(_facts(full_charge={**full, "done_ts": None}), config) == {}


def test_full_charge_that_could_not_reach_100_is_a_default_alert(config):
    full = {"enabled": True, "state": "could_not_finish", "failed_ts": 1_800_000_000,
            "reason": "full charge stopped: could not reach 100% in 14 h; trying again on Dec 11"}
    found = alerts.conditions(_facts(full_charge=full), config)
    alert = found["full_charge_failed"]
    assert alert.title == "Full charge could not reach 100%" and alert.priority == "default"
    assert alert.message == "Full charge stopped: could not reach 100% in 14 h; trying again on Dec 11."
    assert alert.key == "1800000000"
    assert alerts.conditions(_facts(full_charge={**full, "enabled": False}), config) == {}
    assert alerts.conditions(_facts(full_charge={**full, "state": "charging"}), config) == {}


def test_full_charge_alerts_can_be_switched_off_like_the_others(config):
    full = {"enabled": True, "state": "could_not_finish", "failed_ts": 1, "reason": "x", "done_ts": 5}
    config["rules"]["full_charge_done"]["enabled"] = False
    config["rules"]["full_charge_failed"]["enabled"] = False
    assert alerts.conditions(_facts(full_charge=full), config) == {}
    saved = alerts.set_config({"rules": {"full_charge_failed": {"enabled": False}}})
    assert saved["rules"]["full_charge_failed"] == {"enabled": False}
    assert alerts.RULES["full_charge_done"][0] == "Full charge done"


def test_a_grid_plug_that_does_not_confirm_off_after_a_full_charge_is_an_alert(config):
    full = {"enabled": True, "state": "idle", "plug_stuck_ts": 1_800_000_000}
    alert = alerts.conditions(_facts(full_charge=full), config)["full_charge_plug"]
    assert (alert.title, alert.priority, alert.page, alert.key) == (
        "Grid plug did not switch off", "default", "charging", "1800000000")
    assert alert.message == ("The full charge has ended, but the grid charging plug has not confirmed it is off. "
                             "Car charging stays off until it does.")
    assert "full_charge_plug" not in alerts.conditions(_facts(full_charge={**full, "plug_stuck_ts": None}), config)
    config["rules"]["full_charge_plug"]["enabled"] = False
    assert alerts.conditions(_facts(full_charge=full), config) == {}


def test_a_full_charge_stopped_because_the_packs_went_quiet_is_titled_so(config):
    for reason in ("full charge stopped: the battery stopped taking charge, but the packs have not reported "
                   "since 1 PM, so 100% could not be confirmed; trying again on Dec 11",
                   "full charge could not confirm 100% (pack readings missing); trying again on Dec 11"):
        full = {"enabled": True, "state": "could_not_finish", "failed_ts": 1_800_000_000, "reason": reason}
        alert = alerts.conditions(_facts(full_charge=full), config)["full_charge_failed"]
        assert alert.title == "Full charge stopped: 100% could not be confirmed (pack readings missing)"


STUCK_HEADLINE = {"state": "data_stuck", "tone": "warn",
                  "title": "Jackery's cloud is stuck. Last real reading 7:58 PM.",
                  "detail": "The battery's own screen shows its real level."}


def test_a_stuck_cloud_uses_the_lost_contact_alert_and_no_other():
    config = alerts.default_config()
    found = alerts.conditions({"headline": STUCK_HEADLINE, "connection": "error", "soc_pct": 44}, config)
    assert set(found) == {"offline"}
    assert found["offline"].title == "No live data from the battery"
    assert "7:58 PM" in found["offline"].message
    # 15 minutes after the last real reading; the first five have passed.
    assert found["offline"].delay_s == 10 * 60
    config["rules"]["offline"]["after_min"] = 1
    assert alerts.conditions({"headline": STUCK_HEADLINE, "connection": "error"}, config)["offline"].delay_s == 0


def test_the_lock_screen_card_claims_nothing_on_old_numbers():
    summary = {"headline": STUCK_HEADLINE, "charging_now": True,
               "battery": {"soc_pct": 44}, "power": {"grid_w": 0, "solar_w": 900, "output_w": 484}}
    card = alerts.live_content(summary)
    assert (card["state"], card["status"], card["untilTs"]) == ("data_stuck", "No live data", None)
    # Plug off: old solar watts must not start a "Running on solar" card.
    assert alerts.live_content({**summary, "charging_now": False}) is None
    assert alerts.live_content({**summary, "charging_now": False}, final=True)["status"] == "No live data"


# ---------- the manual hold ("Hold charging now") ----------
def _manual_hold_headline(*, at_risk: bool) -> dict:
    """The dashboard's headline while the manual switch holds charging."""
    import ui_overview
    low = 0.0 if at_risk else 40.0
    snapshot = {"lg_protection": {"blocked_now": True, "manual_hold": True, "appliances": []},
                "schedule_projection": {"reserve_soc_pct": 5.0, "plan_feasible": not at_risk,
                                        "scheduled_min_soc_pct": low, "scheduled_sunrise_soc_pct": low}}
    return ui_overview.headline(
        mode="active", decision={"action": "off", "target_sunrise_soc_pct": 50.0}, snapshot=snapshot,
        blocks=[], now=1795214100.0, plan={"type": "flat", "rate_per_kwh": 0.25}, tz=0, aliases={}, charging=False)


def test_a_long_manual_hold_alert_names_the_switch_not_laundry(config):
    headline = _manual_hold_headline(at_risk=False)
    found = alerts.conditions(_facts(headline=headline, laundry={"blocked": True}), config)
    assert list(found) == ["laundry_hold"]
    held = found["laundry_hold"]
    assert held.title == "Charging held for 2 hours" and held.delay_s == 120 * 60
    assert held.message == ('Grid charging is on hold: "Hold charging now" is on. '
                            "Charging stays off until you turn that off in Rules & plugs.")
    assert "laundry" not in held.message and "appliance" not in held.message


def test_a_manual_hold_that_risks_the_reserve_alerts_with_the_way_out(config):
    headline = _manual_hold_headline(at_risk=True)
    found = alerts.conditions(_facts(headline=headline, laundry={"blocked": True}), config)
    assert set(found) == {"reserve_risk", "laundry_hold"}
    message = ('Grid charging is on hold: "Hold charging now" is on. '
               "The battery is on course to fall below the 5% reserve while it stays on. "
               "Turn it off in Rules & plugs, or reduce other loads.")
    assert found["reserve_risk"].message == message and found["laundry_hold"].message == message
    assert found["reserve_risk"].priority == "high"


def test_the_hold_alert_setting_covers_both_kinds_of_hold():
    label = alerts.RULES["laundry_hold"][0]
    assert "laundry" in label and "manual hold" in label
