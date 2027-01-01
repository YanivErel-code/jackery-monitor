"""Alerts: decide when something needs the owner's attention, and what the
lock-screen Live Activity should show. Delivery is apns.py's job.

* `conditions()` turns a plain dict of facts (battery level, headline,
  connection, ...) into the alerts that are true right now. Pure.
* `step()` compares that with what was true last time and returns only
  the alerts to send: one when a condition starts (after its delay, if it
  has one), none while it stays true, and it re-arms once the condition
  has stayed clear for half an hour, so one that comes and goes sends a
  single alert. One that comes back sooner and stays half an hour is
  reported once more. An inverter trip re-arms at once: each one is
  reported. Pure; the caller persists the memory.
* `live_content()` and `live_step()` do the same for the Live Activity:
  what it shows, and whether to start, update or end it.
* `widget_step()` decides when the phone's widgets are worth refreshing.

Config lives in /data/alerts.json; the memory and the recent-alert log in
/data/alerts-state.json so a restart does not repeat alerts already sent.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass
from typing import Any

import full_charge
import live_feed

log = logging.getLogger("alerts")


def _config_file() -> str:
    return os.environ.get("JACKERY_ALERTS_FILE", "/data/alerts.json")


def _state_file() -> str:
    return os.environ.get("JACKERY_ALERTS_STATE_FILE", "/data/alerts-state.json")


RECENT_LIMIT = 50
LOW_BATTERY_CLEAR_MARGIN_PCT = 5.0
# While laundry runs the plan is rebuilt on each new appliance reading, and
# one reading with no finish time plans no grid charging all night. A plan
# that cannot keep the reserve must stay that way this long before it is
# worth a notification; the risk itself is hours ahead.
RESERVE_RISK_HOLD_S = 5 * 60
# After an alert is sent, its condition must stay clear this long before
# the same alert can be sent again; one that comes back sooner is reported
# again only once it has stayed this long.
REARM_AFTER_CLEAR_S = 30 * 60
# Except these, where each occurrence is an event of its own: the AC output
# only reads as recovered once power is really back, so a second trip is a
# second outage.
REARM_AT_ONCE = frozenset({"inverter_trip"})

# name -> (label shown in Settings, defaults). A rule's numeric option, if
# it has one, is listed with its allowed range in OPTION_RANGES.
RULES: dict[str, tuple[str, dict[str, Any]]] = {
    "low_battery": ("Battery low", {"enabled": True, "threshold_pct": 20}),
    "reserve_risk": ("Battery on course to fall below the reserve", {"enabled": True}),
    "charge_failed": ("Plug is on but the battery isn't charging", {"enabled": True}),
    "inverter_trip": ("AC output tripped on overload", {"enabled": True}),
    # Any hold counts: an appliance running, or the "Hold charging now" switch.
    "laundry_hold": ("Grid charging on hold for a long time (laundry or the manual hold)",
                     {"enabled": True, "after_min": 120}),
    "offline": ("Lost contact with the battery", {"enabled": True, "after_min": 15}),
    "backup_failed": ("Backup failed", {"enabled": True}),
    "forecast_drift": ("Forecast has been off for several days", {"enabled": True}),
    "full_charge_done": ("Full charge done", {"enabled": True}),
    "full_charge_failed": ("Full charge could not reach 100%", {"enabled": True}),
    "full_charge_plug": ("Grid plug did not switch off after a full charge", {"enabled": True}),
}
OPTION_RANGES = {"threshold_pct": (5, 95), "after_min": (1, 1440)}


@dataclass(frozen=True)
class Alert:
    rule: str
    title: str
    message: str
    priority: str = "default"     # low (silent) | default | high | urgent
    page: str = "live"            # dashboard page a tap on the notification opens
    delay_s: float = 0.0          # how long the condition must hold first
    key: str = ""                 # a new key on a live condition alerts again


def default_config() -> dict[str, Any]:
    return {"enabled": False, "live_activity": True, "live_solar": True,
            "daily_summary": {"enabled": False, "hour": 7},
            "rules": {name: dict(defaults) for name, (_, defaults) in RULES.items()}}


def _read(path: str) -> dict:
    try:
        with open(path) as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def get_config() -> dict[str, Any]:
    """Stored config laid over the defaults, so a rule added in a later
    version shows up with its default."""
    stored = _read(_config_file())
    config = default_config()
    for key in ("enabled", "live_activity", "live_solar"):
        if key in stored:
            config[key] = bool(stored[key])
    daily = stored.get("daily_summary")
    if isinstance(daily, dict):
        config["daily_summary"].update({k: v for k, v in daily.items() if k in config["daily_summary"]})
    for name, rule in (stored.get("rules") or {}).items():
        if name in config["rules"] and isinstance(rule, dict):
            config["rules"][name].update(
                {k: v for k, v in rule.items() if k in config["rules"][name]})
    return config


def set_config(patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a partial config. Raises ValueError with a plain message on
    anything that would not work."""
    config = get_config()
    if "enabled" in patch:
        config["enabled"] = bool(patch["enabled"])
    for key in ("live_activity", "live_solar"):
        if key in patch:
            config[key] = bool(patch[key])
    daily = patch.get("daily_summary")
    if isinstance(daily, dict):
        if "enabled" in daily:
            config["daily_summary"]["enabled"] = bool(daily["enabled"])
        if "hour" in daily:
            try:
                hour = int(daily["hour"])
            except (TypeError, ValueError):
                raise ValueError("The summary hour must be a whole number.") from None
            if not 0 <= hour <= 23:
                raise ValueError("The summary hour must be between 0 and 23.")
            config["daily_summary"]["hour"] = hour
    for name, rule in (patch.get("rules") or {}).items():
        if name not in config["rules"] or not isinstance(rule, dict):
            raise ValueError(f"Unknown alert: {name}")
        current = config["rules"][name]
        if "enabled" in rule:
            current["enabled"] = bool(rule["enabled"])
        for option, (low, high) in OPTION_RANGES.items():
            if option in rule and option in current:
                try:
                    value = int(rule[option])
                except (TypeError, ValueError):
                    raise ValueError(f"{option} must be a whole number.") from None
                if not low <= value <= high:
                    raise ValueError(f"{option} must be between {low} and {high}.")
                current[option] = value
    _write(_config_file(), config)
    return config


def load_state() -> dict[str, Any]:
    state = _read(_state_file())
    return {"memory": state.get("memory") or {}, "recent": state.get("recent") or [],
            "live": state.get("live") or {}, "widgets": state.get("widgets") or {},
            "daily": state.get("daily") or {}}


def save_state(state: dict[str, Any]) -> None:
    try:
        _write(_state_file(), {"memory": state["memory"], "recent": state["recent"][:RECENT_LIMIT],
                              "live": state.get("live") or {}, "widgets": state.get("widgets") or {},
            "daily": state.get("daily") or {}})
    except OSError as error:
        log.warning("could not save alert state: %s", error)


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _whole(value: Any) -> int:
    """Round the way the dashboard and the phone do: halves go up.
    Python's round() sends 26.5 to 26, which left the lock screen a
    point behind the app."""
    return math.floor((_num(value) or 0) + 0.5)


def _hours(minutes: float) -> str:
    if minutes < 60:
        return f"{int(minutes)} minutes"
    hours = minutes / 60
    return f"{hours:g} hour" + ("" if hours == 1 else "s")


def conditions(facts: dict[str, Any], config: dict[str, Any],
               active: set[str] | None = None) -> dict[str, Alert]:
    """The alerts whose condition holds right now, by rule name.

    `active` names the rules that were already firing; the low-battery
    rule uses it to stay on until the level has recovered by a margin,
    so a level hovering at the threshold does not alert repeatedly."""
    active = active or set()
    rules = config["rules"]
    headline = facts.get("headline") or {}
    state, tone = headline.get("state"), headline.get("tone")
    title, detail = headline.get("title") or "", headline.get("detail") or ""
    found: dict[str, Alert] = {}

    def on(name: str) -> bool:
        return bool(rules.get(name, {}).get("enabled"))

    soc = _num(facts.get("soc_pct"))
    if on("low_battery") and soc is not None:
        threshold = float(rules["low_battery"]["threshold_pct"])
        limit = threshold + (LOW_BATTERY_CLEAR_MARGIN_PCT if "low_battery" in active else 0)
        if soc <= threshold or ("low_battery" in active and soc < limit):
            found["low_battery"] = Alert(
                "low_battery", "Battery low",
                f"The battery is at {soc:.0f}%. {title}".strip(),
                priority="high")

    if on("charge_failed") and state == "not_charging":
        found["charge_failed"] = Alert(
            "charge_failed", "Battery isn't charging", f"{title} {detail}".strip(),
            priority="high", page="charging")

    if on("reserve_risk") and tone == "alert" and state != "not_charging":
        found["reserve_risk"] = Alert(
            "reserve_risk", "Battery heading below the reserve", f"{title} {detail}".strip(),
            priority="high", page="charging", delay_s=RESERVE_RISK_HOLD_S)

    watchdog = facts.get("watchdog") or {}
    if on("inverter_trip") and (watchdog.get("hw_trip_active") or watchdog.get("error_message")):
        found["inverter_trip"] = Alert(
            "inverter_trip", "AC output tripped",
            watchdog.get("error_message")
            or "The inverter tripped on overload. The app is trying to turn AC back on.",
            priority="urgent")

    if on("laundry_hold") and (facts.get("laundry") or {}).get("blocked"):
        minutes = float(rules["laundry_hold"]["after_min"])
        found["laundry_hold"] = Alert(
            "laundry_hold", f"Charging held for {_hours(minutes)}", f"{title} {detail}".strip(),
            page="charging", delay_s=minutes * 60)

    connection = facts.get("connection")
    if on("offline") and connection is not None and connection != "connected":
        minutes = float(rules["offline"]["after_min"])
        stuck = state == "data_stuck"
        found["offline"] = Alert(
            "offline", "No live data from the battery" if stuck else "Lost contact with the battery",
            f"{title} {detail}".strip() if stuck
            else f"The monitor has had no data from the battery for {_hours(minutes)}.",
            # A stuck cloud is noticed after some quiet minutes; they count.
            priority="high", delay_s=max(0.0, minutes * 60 - (live_feed.QUIET_S if stuck else 0)))

    backup = facts.get("backup_last_run") or {}
    if on("backup_failed") and backup and not backup.get("ok"):
        found["backup_failed"] = Alert(
            "backup_failed", "Backup failed",
            str(backup.get("error") or "The last backup did not complete."),
            # Backups run in the small hours and can wait until morning.
            priority="low", page="settings", key=str(backup.get("ts") or ""))

    health = facts.get("forecast_health") or {}
    if on("forecast_drift") and health.get("status") == "drifting":
        found["forecast_drift"] = Alert(
            "forecast_drift", f"Forecast running too {health.get('direction')}",
            str(health.get("message") or ""),
            # Nothing to act on at night; one alert per episode.
            priority="low", page="history")

    # Periodic full charge (full_charge.py): `done_ts` is set by the caller
    # while a finished one is recent; each full charge alerts once.
    full = facts.get("full_charge") or {}
    if on("full_charge_done") and full.get("done_ts"):
        found["full_charge_done"] = Alert(
            "full_charge_done", "Full charge done",
            "The battery reached 100%, so the packs could balance.",
            priority="low", page="charging", key=str(int(full["done_ts"])))
    if on("full_charge_failed") and full.get("enabled") and full.get("state") == "could_not_finish":
        found["full_charge_failed"] = Alert(
            "full_charge_failed",
            # Pack readings that stopped are not a battery that could not reach 100%.
            full_charge.PACKS_MISSING_TITLE if full_charge.packs_went_quiet(full.get("reason"))
            else "Full charge could not reach 100%",
            _sentence(full.get("reason")) or "The battery did not reach 100%.",
            page="charging", key=str(int(full["failed_ts"])) if full.get("failed_ts") else "not_possible")
    if on("full_charge_plug") and full.get("plug_stuck_ts"):
        found["full_charge_plug"] = Alert(
            "full_charge_plug", "Grid plug did not switch off",
            "The full charge has ended, but the grid charging plug has not confirmed it is off. "
            "Car charging stays off until it does.",
            page="charging", key=str(int(full["plug_stuck_ts"])))

    return found


def _sentence(text: Any) -> str:
    """A plan reason as a sentence: first letter up, a full stop at the end."""
    text = str(text or "").strip()
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    return text if text.endswith(".") else text + "."


def step(memory: dict[str, dict], current: dict[str, Alert], now: float) -> list[Alert]:
    """Update `memory` in place and return the alerts to send now.

    An alert is sent when its condition has held for its delay. After
    that the same alert is sent again only if the condition stays clear
    for REARM_AFTER_CLEAR_S and then comes back, or comes back sooner and
    stays that long: a fix that did not last is worth saying, a condition
    that flickers is not."""
    to_send: list[Alert] = []
    for entry in memory.values():
        for stamp in ("since", "cleared_at", "returned_at"):
            if entry.get(stamp, now) > now:
                entry[stamp] = now      # the clock was set back: do not wait it out
    for name in list(memory):
        if name in current:
            continue
        entry = memory[name]
        if entry.get("sent_key") is None or name in REARM_AT_ONCE:
            del memory[name]            # never sent, or every occurrence counts: start afresh
            continue
        entry.pop("returned_at", None)
        if now - entry.setdefault("cleared_at", now) >= REARM_AFTER_CLEAR_S:
            del memory[name]            # clear for long enough: re-arm
    for name, alert in current.items():
        entry = memory.setdefault(name, {"since": now, "sent_key": None})
        if entry.pop("cleared_at", None) is not None:
            entry["returned_at"] = now  # back before it re-armed
        if entry["sent_key"] != alert.key:
            if now - entry["since"] >= alert.delay_s:
                entry["sent_key"] = alert.key
                entry.pop("returned_at", None)
                to_send.append(alert)
        elif now - entry.get("returned_at", now) >= max(REARM_AFTER_CLEAR_S, alert.delay_s):
            del entry["returned_at"]    # back to stay: say so once
            to_send.append(alert)
    return to_send


def active_rules(memory: dict[str, dict]) -> set[str]:
    """Rules whose alert has been sent and whose condition still holds."""
    return {name for name, entry in memory.items()
            if entry.get("sent_key") is not None and "cleared_at" not in entry}


def undelivered(memory: dict[str, dict], alert: Alert) -> None:
    """Forget that `alert` was sent so the next pass tries it again."""
    if alert.rule in memory:
        memory[alert.rule]["sent_key"] = None


def record(state: dict[str, Any], alert: Alert, now: float, error: str | None) -> None:
    """Log one send. A failure that is still failing on a retry updates
    its existing row, so an outage does not flood the log."""
    last = next((r for r in state["recent"] if r["rule"] == alert.rule), None)
    if error and last and not last["delivered"] and last["key"] == alert.key:
        last.update(ts=now, error=error)
        return
    state["recent"].insert(0, {**asdict(alert), "ts": now, "delivered": error is None, "error": error})
    del state["recent"][RECENT_LIMIT:]


# ---- Live Activity ----------------------------------------------------

# Headline states that are worth a place on the lock screen while they last.
LIVE_STATES = {"charging", "charging_peak", "hold"}
LIVE_REFRESH_S = 10 * 60
LIVE_LINGER_S = 15 * 60          # how long a finished card stays on the lock screen
LIVE_POWER_STEP_W = 50.0
LIVE_POWER_MIN_GAP_S = 120
# A laundry hold's end time is the appliance reading's time plus whole
# minutes, so it wobbles by seconds from one reading to the next. Moving
# less than this is the same end time; the periodic refresh keeps it honest.
LIVE_UNTIL_STEP_S = 90.0
# Solar swings with every cloud and its card is up all day, so its power
# readings are pushed less often to spare the phone's battery.
LIVE_SOLAR_POWER_MIN_GAP_S = 300
LIVE_SOLAR_MIN_W = 100.0
# iOS ends a Live Activity that has run for eight hours; replace it before then.
LIVE_MAX_AGE_S = 7.5 * 3600
LIVE_STATUS = {
    "charging": "Charging", "charging_peak": "Charging at peak rate", "hold": "Grid charging on hold",
    "not_charging": "Not charging", "scheduled": "Charge scheduled", "solar_enough": "Solar is enough",
    "manual": "Automatic charging off", "data_stuck": "No live data",
}


def _solar_card(summary: dict[str, Any]) -> tuple[str, str] | None:
    """Status and title for the card while solar is coming in and nothing
    else is going on, or None when the panels are not producing."""
    power, battery = summary.get("power") or {}, summary.get("battery") or {}
    solar, home = _num(power.get("solar_w")) or 0.0, _num(power.get("output_w")) or 0.0
    if solar < LIVE_SOLAR_MIN_W:
        return None
    soc = _num(battery.get("soc_pct")) or 0.0
    if soc >= 99.5:
        return "Running on solar", "The battery is full; solar is running the home."
    if solar <= home:
        return "Running on solar", "Solar is covering part of what the home uses."
    hours = _num(battery.get("time_to_full_h"))
    if not hours or hours <= 0:
        return "Charging from solar", "The battery is gaining from solar."
    left = "under an hour" if hours < 1 else f"about {_whole(hours)} h"
    return "Charging from solar", f"Full in {left} at this rate."


def live_content(summary: dict[str, Any], *, final: bool = False, solar: bool = True) -> dict[str, Any] | None:
    """What the Live Activity shows, or None when nothing is going on.
    `final` builds the closing state for an activity that is ending.
    With `solar`, charging from the panels counts as something going on.

    The keys are the app's ChargingAttributes.ContentState, field for
    field: the phone silently drops a push it cannot decode."""
    headline = summary.get("headline") or {}
    state = headline.get("state")
    status, title, tone = LIVE_STATUS.get(state), headline.get("title") or "", headline.get("tone") or "ok"
    if state == "data_stuck":
        # The numbers are old, so nothing may be claimed about charging or
        # solar. A card stays up only while the grid plug is on.
        if not final and not summary.get("charging_now"):
            return None
    elif state not in LIVE_STATES:
        sunny = _solar_card(summary) if solar and not final else None
        if sunny:
            state, tone, (status, title) = "solar", "ok", sunny
        elif not final:
            return None
        else:
            status = "Charging finished"
    power, battery = summary.get("power") or {}, summary.get("battery") or {}
    return {
        "socPct": _whole(battery.get("soc_pct")),
        "state": state or "",
        "status": status,
        "title": title,
        "tone": tone,
        "gridW": _whole(power.get("grid_w")),
        "solarW": _whole(power.get("solar_w")),
        "outputW": _whole(power.get("output_w")),
        "untilTs": _num(summary.get("until_ts")) if state in LIVE_STATES else None,
    }


def _power_moved(before: Any, after: Any) -> bool:
    """A reading changed enough to redraw: it started or stopped, or moved
    by 50 W and a tenth of its value. Smaller wobbles are noise."""
    before, after = _num(before) or 0.0, _num(after) or 0.0
    if (before > 0) != (after > 0):
        return True
    return abs(after - before) >= max(LIVE_POWER_STEP_W, 0.1 * before)


def _until_moved(before: Any, after: Any) -> bool:
    """An end time appeared, went away, or really moved."""
    before, after = _num(before), _num(after)
    if before is None or after is None:
        return (before is None) != (after is None)
    return abs(after - before) > LIVE_UNTIL_STEP_S


def live_step(memory: dict[str, Any], content: dict[str, Any] | None, now: float) -> str | None:
    """Update `memory` in place and say what to do: "start", "update",
    "finish", "resume", "rotate", "end" or nothing. The card draws the power flowing
    between solar, grid, battery and home, so a real change in any of them
    is pushed (at most every two minutes), as is a change of level, status,
    colour or end time (at once); readings that only wobble, and an end
    time that moved by seconds, wait for the periodic refresh.

    When charging stops the card is not ended: it shows the final state
    ("finish") and is ended only after LIVE_LINGER_S. If charging or a hold
    begins again meanwhile, the same card carries on ("resume"). Ending it
    and starting another would leave two on the lock screen, because iOS
    keeps an ended card for a while and it cannot be removed early.

    A card that has been up for LIVE_MAX_AGE_S is replaced ("rotate"),
    because iOS ends one itself after eight hours."""
    if content is None:
        if not memory:
            return None
        ended = memory.get("ended_ts")
        if ended is None:
            memory["ended_ts"] = now
            return "finish"
        if now - ended >= LIVE_LINGER_S:
            memory.clear()
            return "end"
        return None
    old = (memory.get("content") is not None
           and now - memory.get("card_ts", memory.get("started_ts", now)) >= LIVE_MAX_AGE_S)
    if memory.get("ended_ts") is not None:
        del memory["ended_ts"]
        memory.update(content=content, pushed_ts=now, started_ts=now)
        if old:
            memory["card_ts"] = now
        return "rotate" if old else "resume"
    if old:
        memory.update(content=content, pushed_ts=now, card_ts=now)
        return "rotate"
    previous = memory.get("content")
    if previous is None:
        memory.update(content=content, pushed_ts=now, started_ts=now, card_ts=now)
        return "start"
    since = now - memory.get("pushed_ts", 0)
    # The tone is the card's colour: a hold turning from orange to red says
    # the reserve is now at risk, with the same status and wording.
    changed = (any(previous.get(k) != content.get(k) for k in ("socPct", "state", "title", "tone"))
               or _until_moved(previous.get("untilTs"), content.get("untilTs")))
    # Every push wakes the phone, so power changes are spaced out to spare its battery.
    gap = LIVE_SOLAR_POWER_MIN_GAP_S if content.get("state") == "solar" else LIVE_POWER_MIN_GAP_S
    flow = (since >= gap
            and any(_power_moved(previous.get(k), content.get(k)) for k in ("gridW", "solarW", "outputW")))
    if changed or flow or since >= LIVE_REFRESH_S:
        memory.update(content=content, pushed_ts=now)
        return "update"
    return None


# ---- Widgets ----------------------------------------------------------

WIDGET_LEVEL_GAP_S = 15 * 60


def widget_step(memory: dict[str, Any], summary: dict[str, Any], now: float) -> bool:
    """Whether to ask the phone's widgets to refresh, updating `memory`.
    A change of status goes out at once; a change of battery level waits
    until 15 minutes after the last push, because iOS gives widget pushes
    a small daily budget and the widgets refresh on a timer anyway."""
    headline = summary.get("headline") or {}
    shown = {"state": headline.get("state"), "soc": _whole((summary.get("battery") or {}).get("soc_pct"))}
    previous = memory.get("shown")
    if previous is None:
        memory.update(shown=shown, pushed_ts=now)
        return False                    # nothing to compare with yet
    if previous == shown:
        return False
    if previous["state"] == shown["state"] and now - memory.get("pushed_ts", 0) < WIDGET_LEVEL_GAP_S:
        return False
    memory.update(shown=shown, pushed_ts=now)
    return True


# ---- Morning summary --------------------------------------------------

def daily_summary_due(memory: dict[str, Any], config: dict[str, Any], now: float, tz_offset_seconds: int) -> bool:
    """True once a day, at or after the chosen local hour. Marks the day as
    done, so a restart later that day does not send it again; a day whose
    hour has already passed when the summary is switched on is skipped."""
    daily = config["daily_summary"]
    local = now + tz_offset_seconds
    day, hour = int(local // 86400), int(local % 86400 // 3600)
    if not daily["enabled"]:
        memory.pop("day", None)
        return False
    if memory.get("day") is None:
        # Just switched on: start with the next time the hour comes round.
        memory["day"] = day if hour >= daily["hour"] else day - 1
        return False
    if day > memory["day"] and hour >= daily["hour"]:
        memory["day"] = day
        return True
    return False


def daily_summary_alert(*, soc_pct: Any, solar_today_kwh: Any, grid_yesterday: dict | None) -> Alert:
    parts = []
    soc = _num(soc_pct)
    if soc is not None:
        parts.append(f"Battery at {_whole(soc)}%.")
    solar = _num(solar_today_kwh)
    if solar is not None:
        parts.append(f"Solar expected today: {solar:.1f} kWh.")
    if grid_yesterday and _num(grid_yesterday.get("kwh")) is not None:
        kwh, cost = _num(grid_yesterday["kwh"]) or 0.0, _num(grid_yesterday.get("cost")) or 0.0
        parts.append(f"Yesterday's grid power: {kwh:.1f} kWh, ${cost:.2f}." if kwh > 0
                     else "No grid power was bought yesterday.")
    return Alert("daily_summary", "Jackery this morning", " ".join(parts) or "No data yet.", page="live")

