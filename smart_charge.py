"""
Smart grid-charge controller.

Live interval forecasts are projected through the complete proposed charge
schedule. Reserve protection comes first, sunrise SOC second, and tariff
preference third. Unmet constraints are reported rather than assumed feasible.
Partial intervals, charging holds and the persisted commanded-time budget are
included. Predictions remain conditional on measured inputs and configured power.

Toggles a Kasa smart plug ON/OFF to grid-charge the Jackery only when the
forecast says solar won't bridge to the next sunrise. Schedules charging
during the cheapest TOU hours in the gap.

Three modes (the user picks via Automation tab):
  - off:    no decisions, no toggling. Idle.
  - test:   decisions computed and logged, but the plug is NEVER toggled.
            Used to validate behavior over a few days before going live.
  - active: full control — toggles Kasa plug per decisions.

Decision policy is deterministic and rule-based, NOT machine-learned. The
goal is simple: SOC at sunrise must be ≥ target_sunrise_soc_pct. Overshoot
is fine; undershoot is failure.

Compatibility algorithm (legacy start-stamped snapshots only):
  1. Pull the *baseline* (counterfactual) forecast — what SOC would do
     with NO AC charging. If predicted_sunrise_soc ≥ target, solar/coast
     will bridge it: action=off, done.
  2. Else compute the energy deficit:
        deficit_kwh = (target - baseline_predicted) * capacity_wh / 100 / 1000
        needed_hours = ceil(deficit_kwh * 1000 / max_charge_w)
  3. Build the set of *planned ON hours* — the hours when the plug
     should be on. The window is bounded by [now, sunrise - SUNRISE_MARGIN_S]
     so charging finishes 1h before sunrise (buffer for charge-curve tail
     and forecast error). Within that window:
       * The HOUR ENDING at (sunrise - margin) is mandatory — anchor the
         schedule against the deadline.
       * Pick the cheapest (needed_hours - 1) other hours from the rest.
       * The result may be discontinuous (e.g., cheap evening + hour
         right before margin) — the plug toggles between segments.
  4. Decide:
       * if `now_hour ∈ planned_hours` → on
       * elif now ≥ (sunrise - margin) AND the pre-sunrise forecast
         still has a deficit → on, including a partial final-hour top-up
       * after sunrise, extend only while current soc < target
       * else → off
  5. Mid-session check: every tick the baseline forecast is recomputed
     from the *current* SOC. If baseline_predicted_sunrise rises to ≥
     target during the session, step 1 short-circuits to off — we're
     done early (Q4).
  6. Re-entry: if SOC drifts below target after a target-hit and we're
     still pre-sunrise, step 1 will once again show baseline < target
     and the planner re-fires (Q5: overshoot ok, undershoot not).

Safety:
  - Test mode lets the user observe a few days of decisions without any
    plug movement.
  - Legacy compatibility plans are marked unvalidated and cannot authorize
    live control in the server. The live scheduler validates the entire path.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from charge_rate import DEFAULT_CHARGE_W
from forecast_guard import EnergyReconciliation, LoadNowcast

log = logging.getLogger("smart_charge")

CONFIG_PATH = os.environ.get("JACKERY_SMART_CHARGE_FILE", "/data/smart_charge.json")

DEFAULT_CONFIG: dict[str, Any] = {
    "mode": "off",                       # off | test | active
    "kasa_device_host": None,           # which saved Kasa plug = the grid input
    "target_sunrise_soc_pct": 25,        # SOC we want at sunrise
    "reserve_soc_pct": 10,
    "max_charge_w": DEFAULT_CHARGE_W,
    "ac_input_excludes_load": False,     # confirmed battery-side AC metering
    "ac_supply_limit_w": None,          # shared charging + bypass outlet limit
    "max_on_duration_minutes": 480,      # safety cap per dusk-dawn cycle
    "claude_enabled": False,             # optional decision narrator
    "lg_interlock_enabled": False,
    "lg_device_ids": [],
    "lg_manual_hold": False,
    # Periodic full charge so the packs balance (full_charge.py).
    "full_charge_enabled": False,
    "full_charge_every_months": 3,
}

# Decisions are persisted to energy_db.smart_charge_decisions by the server,
# not held in-memory here. That way they survive container restarts and can
# be joined to the actual SOC samples for predicted-vs-actual analytics.

# Charging finishes this many seconds before sunrise. Buffer for charge-
# curve tail-off (last few % charge slowly), Kasa toggle latency, and
# forecast error. 1h was the user's pick; tweak per device if needed.
SUNRISE_MARGIN_S = 3600

_config_lock = threading.Lock()


# ---------- Config persistence ----------
def _validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Coerce a config dict into a normalized shape; bad fields fall back
    to defaults."""
    out = dict(DEFAULT_CONFIG)
    if not isinstance(cfg, dict):
        return out
    mode = str(cfg.get("mode") or "off").lower()
    if mode in ("off", "test", "active"):
        out["mode"] = mode
    if cfg.get("kasa_device_host"):
        out["kasa_device_host"] = str(cfg["kasa_device_host"])[:128]
    try:
        v = int(cfg.get("target_sunrise_soc_pct") or 25)
        if 5 <= v <= 95:
            out["target_sunrise_soc_pct"] = v
    except (TypeError, ValueError):
        pass
    try:
        v = int(cfg.get("max_charge_w") or DEFAULT_CHARGE_W)
        if 50 <= v <= 5000:
            out["max_charge_w"] = v
    except (TypeError, ValueError):
        pass
    try:
        reserve = float(cfg.get("reserve_soc_pct", 10))
        if not isinstance(cfg.get("reserve_soc_pct"), bool) and math.isfinite(reserve) and 0 <= reserve <= 95:
            out["reserve_soc_pct"] = reserve
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        v = int(cfg.get("max_on_duration_minutes") or 480)
        if 30 <= v <= 1440:
            out["max_on_duration_minutes"] = v
    except (TypeError, ValueError):
        pass
    out["claude_enabled"] = bool(cfg.get("claude_enabled"))
    out["ac_input_excludes_load"] = cfg.get("ac_input_excludes_load") is True
    limit = cfg.get("ac_supply_limit_w")
    if (isinstance(limit, (int, float)) and not isinstance(limit, bool)
            and math.isfinite(limit) and 50 <= limit <= 20000):
        out["ac_supply_limit_w"] = float(limit)
    out["lg_interlock_enabled"] = cfg.get("lg_interlock_enabled") is True
    out["full_charge_enabled"] = cfg.get("full_charge_enabled") is True
    months = cfg.get("full_charge_every_months")
    if valid_full_charge_months(months):
        out["full_charge_every_months"] = int(months)
    out["lg_manual_hold"] = cfg.get("lg_manual_hold") is True
    selected = cfg.get("lg_device_ids")
    if isinstance(selected, list) and len(selected) <= 32:
        out["lg_device_ids"] = list(dict.fromkeys(
            value for value in selected if isinstance(value, str)
            and 1 <= len(value) <= 256 and all(character.isalnum() or character in "_-" for character in value)))
    return out


def valid_full_charge_months(value: Any) -> bool:
    """A whole number of months from 1 to 12 (3.0 counts as 3)."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value == int(value) and 1 <= value <= 12)


def _load_raw() -> dict[str, Any]:
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning("smart_charge config unreadable (%s); using defaults", e)
        return {}


def _is_per_device_shape(data: dict[str, Any]) -> bool:
    """Per-device file format: {"by_device": {"<sn>": {...}, ...}}.
    Legacy: a single config dict at the top level."""
    return isinstance(data, dict) and isinstance(data.get("by_device"), dict)


def has_user_set_field(device_sn: str | None, field: str) -> bool:
    """Return True iff `field` has been explicitly persisted on disk
    for `device_sn` (vs the in-memory default merging through). The
    device_params resolver uses this to know when the user has
    expressed a preference via the Smart-charge form, so an auto-fit
    doesn't silently override it.

    `get_config()` always returns DEFAULT_CONFIG-merged values so it
    can't be used to distinguish — we have to inspect _load_raw."""
    if not device_sn or not field:
        return False
    with _config_lock:
        data = _load_raw()
    if _is_per_device_shape(data):
        per = data.get("by_device", {}).get(device_sn) or {}
        return field in per
    # Legacy single-config — treat as the active device's, if any field
    # is present we say yes.
    return field in data


def get_config(device_sn: str | None = None) -> dict[str, Any]:
    """Read this device's config. With no device_sn, returns the legacy
    single-config shape — for back-compat with callers that haven't been
    updated. New callers should always pass device_sn."""
    with _config_lock:
        data = _load_raw()
    if _is_per_device_shape(data):
        if device_sn:
            return _validate_config(data["by_device"].get(device_sn) or {})
        # No device_sn but per-device format on disk → return defaults.
        return dict(DEFAULT_CONFIG)
    # Legacy single-config file. If a device_sn was given, treat the
    # legacy config as that device's config (one-time migration on save).
    return _validate_config(data)


def set_config(cfg: dict[str, Any], device_sn: str | None = None) -> dict[str, Any]:
    """Validate + persist + return the saved config for a device. With
    no device_sn, writes in legacy single-config shape (back-compat)."""
    with _config_lock:
        existing = _load_raw()
        previous = ((existing.get("by_device", {}).get(device_sn) or {})
                    if _is_per_device_shape(existing) else existing)
        effective = dict(cfg) if isinstance(cfg, dict) else {}
        for key in ("lg_interlock_enabled", "lg_device_ids", "lg_manual_hold", "reserve_soc_pct",
                    "ac_input_excludes_load", "ac_supply_limit_w",
                    "full_charge_enabled", "full_charge_every_months"):
            if key not in effective and key in previous:
                effective[key] = previous[key]
        validated = _validate_config(effective)
        if device_sn:
            # Migrate legacy single-config to per-device on first write
            # by stuffing the old config into the by_device map under
            # the legacy "default" key, so the previous behavior survives.
            if not _is_per_device_shape(existing):
                migrated = {"by_device": {}}
                if existing and "mode" in existing:
                    migrated["by_device"]["__legacy__"] = existing
                existing = migrated
            existing["by_device"][device_sn] = validated
            payload = existing
        else:
            payload = validated
        os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, CONFIG_PATH)
    log.info("smart_charge config saved: device=%s mode=%s target=%s",
             device_sn or "(legacy)",
             validated["mode"], validated["target_sunrise_soc_pct"])
    return validated


def get_all_configs() -> dict[str, dict[str, Any]]:
    """Map of device_sn → config for every device that has one. Used
    by the periodic loop so it can iterate all enabled devices."""
    with _config_lock:
        data = _load_raw()
    if _is_per_device_shape(data):
        return {
            sn: _validate_config(cfg)
            for sn, cfg in data["by_device"].items()
            if sn != "__legacy__"
        }
    # Legacy single-config: no device association — return empty so
    # the loop doesn't double-evaluate against the active device.
    return {}


# ---------- Decision plan ----------
@dataclass
class Plan:
    """A snapshot of what the controller has decided to do RIGHT NOW.

    The server caller turns `action` into a Kasa toggle in active mode or
    just logs it in test mode.

    `predicted_sunrise_soc_pct` is the no-intervention display forecast.
    `scheduled_sunrise_soc_pct` is the conditional projection with the
    actual proposed ON intervals; it is not substituted into the baseline.
    `baseline_predicted_sunrise_soc_pct` is the *counterfactual* —
    what SOC would be at sunrise if the AC stayed OFF from now on.
    The controller bases its deficit + needs-charge decision on the
    counterfactual; the display value is for the UI/log.

    `planned_hours` is the set of hour-aligned unix timestamps where
    the plug is scheduled to be ON for this dusk-dawn cycle. May be
    discontinuous — the plug toggles between segments. Empty for
    skip/off-at-source decisions.

    `extension_active` is true when the plug is on past the planned
    window because SOC was still under target at margin time
    (the post-sunrise lock-in).
    """
    action: str                                # "on" | "off" | "skip"
    reason: str
    mode: str                                  # off | test | active
    decided_at: int                            # unix ts
    current_soc_pct: float | None = None
    predicted_sunrise_soc_pct: float | None = None
    baseline_predicted_sunrise_soc_pct: float | None = None
    target_sunrise_soc_pct: float = 25.0
    deficit_kwh: float = 0.0
    window_start: int | None = None
    window_end: int | None = None
    sunrise_ts: int | None = None
    cheapest_rate: float | None = None         # $/kWh in the chosen window
    planned_hours: list[int] | None = None
    extension_active: bool = False
    lg_protection: dict[str, Any] | None = None
    planned_intervals: list[dict[str, int]] | None = None
    scheduled_sunrise_soc_pct: float | None = None
    scheduled_min_soc_pct: float | None = None
    scheduled_trajectory: list[dict[str, float]] | None = None
    reserve_soc_pct: float | None = None
    plan_feasible: bool | None = None
    warnings: list[str] | None = None
    trajectory_validated: bool | None = None
    remaining_charge_seconds: float | None = None
    retained_charge_until_ts: int | None = None
    schedule_policy: str | None = None
    load_nowcast: LoadNowcast | None = None
    energy_reconciliation: EnergyReconciliation | None = None
    # Closed-loop check of the previous ON command (charge_verify.assess).
    charge_verification: dict[str, Any] | None = None
    # Periodic full charge status (full_charge.public); set by the server.
    full_charge: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _find_next_sunrise(forecast_hours: list[dict[str, Any]]) -> int | None:
    """Return the start of the first sunlit interval after a dark one.

    Current forecasts mark interval ends (and carry duration_h), so the
    prior dark row ends precisely when the first sunlit hour begins.
    Legacy caller-provided rows without duration_h remain start-stamped.
    """
    if not forecast_hours:
        return None
    seen_dark = (forecast_hours[0].get("solar_w") or 0) <= 0
    for h in forecast_hours:
        sun = (h.get("solar_w") or 0) > 0
        if seen_dark and sun:
            return round(h["ts"] - h.get("duration_h", 0) * 3600)
        if not sun:
            seen_dark = True
    return None


def _predicted_sunrise_soc(forecast_hours: list[dict[str, Any]],
                           sunrise_ts: int) -> float | None:
    """Return predicted_soc at the last dark hour before sunrise — the
    trough we're trying to keep above target. Returns None if the
    forecast doesn't span far enough to find it."""
    for i, h in enumerate(forecast_hours):
        interval_start = round((h.get("ts") or 0) - h.get("duration_h", 0) * 3600)
        if interval_start == sunrise_ts and i > 0:
            return float(forecast_hours[i - 1].get("predicted_soc") or 0)
    return None


def _pick_planned_hours(candidates: list[tuple[int, float]],
                        needed_hours: int,
                        mandatory_hour: int | None) -> list[int]:
    """Choose which hour-aligned timestamps to be ON.

    `candidates` is [(hour_start_ts, rate_per_kwh), ...] for the eligible
    hours [now_floor, sunrise - margin). `needed_hours` is how many
    hours of charging the deficit math says we need. `mandatory_hour`
    is the hour-start that MUST be included (the anchor adjacent to
    the sunrise margin) — None when the available window is empty.

    Picks `needed_hours` cheapest, with `mandatory_hour` always included
    if present in candidates. If `needed_hours` ≥ len(candidates), uses
    them all. Returns hour-starts sorted ascending.
    """
    if not candidates or needed_hours <= 0:
        return []
    if needed_hours >= len(candidates):
        return sorted(c[0] for c in candidates)

    if mandatory_hour is not None and any(c[0] == mandatory_hour for c in candidates):
        rest = [c for c in candidates if c[0] != mandatory_hour]
        # Cheapest among the rest, tie-break by latest so we hug the
        # deadline; we already have the mandatory anchor included.
        rest_sorted = sorted(rest, key=lambda c: (c[1], -c[0]))
        chosen_rest = [c[0] for c in rest_sorted[:needed_hours - 1]]
        return sorted([mandatory_hour, *chosen_rest])

    # No mandatory anchor in this set (e.g. now is past the anchor) —
    # fall back to plain cheapest-N, latest-tie-break.
    sorted_by_cost = sorted(candidates, key=lambda c: (c[1], -c[0]))
    return sorted(c[0] for c in sorted_by_cost[:needed_hours])


def _legacy_compute_plan(
    *,
    config: dict[str, Any],
    current_soc_pct: float | None,
    forecast: dict[str, Any],
    cost_plan: dict[str, Any],
    capacity_wh: int,
    baseline_forecast: dict[str, Any] | None = None,
    tz_offset_seconds: int = 0,
    now_ts: float | None = None,
    forecast_unavailable_reason: str | None = None,
    charge_not_before_ts: float | None = None,
    charging_unavailable: bool = False,
) -> Plan:
    """Pure function: given inputs, decide what to do. No side effects.

    `forecast` is the with-AC-floor forecast — what the user will see
    on the dashboard, since the floor models the controller's own
    intervention. The displayed `predicted_sunrise_soc_pct` comes from
    here.

    `baseline_forecast` is the *counterfactual* (no-AC) forecast — what
    SOC would do if the plug stayed off from now on. The deficit and
    "do we need to charge" decision come from this. Defaults to
    `forecast` for back-compat with callers that haven't been updated;
    those callers will compute zero deficit when the floor is at target
    (the floor masks the underlying need).

    `forecast_unavailable_reason` lets callers explain *why* they
    couldn't supply a forecast — e.g. "calibrating: 8 of 24h captured" —
    so the decision row carries useful context instead of a generic
    error. Falls back to a "set location first" hint when not provided.

    `charge_not_before_ts` excludes earlier charging slots and extensions;
    `charging_unavailable` removes all slots when a hold has no reliable end.
    These planning constraints never authorize a physical plug ON command.
    """
    now = int(now_ts or time.time())
    mode = str(config.get("mode") or "off")
    target = float(config.get("target_sunrise_soc_pct") or 25)

    # Mode=off short-circuits but still returns a Plan so the UI can render
    # status.
    if mode == "off":
        return Plan(action="skip", reason="smart-charge disabled (mode=off)",
                    mode=mode, decided_at=now,
                    current_soc_pct=current_soc_pct,
                    target_sunrise_soc_pct=target)

    fc = forecast.get("forecast") or []
    if not fc:
        reason = forecast_unavailable_reason or "no forecast yet — set location first"
        return Plan(action="off", reason=reason,
                    mode=mode, decided_at=now,
                    current_soc_pct=current_soc_pct,
                    target_sunrise_soc_pct=target)

    sunrise_ts = _find_next_sunrise(fc)
    if sunrise_ts is None:
        return Plan(action="off", reason="no upcoming sunrise in forecast",
                    mode=mode, decided_at=now,
                    current_soc_pct=current_soc_pct,
                    target_sunrise_soc_pct=target)

    # Display prediction (from the with-floor forecast — this is what
    # the dashboard shows the user).
    predicted = _predicted_sunrise_soc(fc, sunrise_ts)

    # Counterfactual: what would SOC be if AC stayed OFF the whole night?
    # If the caller didn't pass a separate baseline, the with-floor
    # forecast is the only thing we have; use it (back-compat). New
    # callers always pass an explicit baseline so the deficit math
    # isn't masked by the floor.
    bfc = (baseline_forecast or forecast).get("forecast") or []
    baseline_predicted = _predicted_sunrise_soc(bfc, sunrise_ts)
    if baseline_predicted is None:
        baseline_predicted = predicted

    if predicted is None:
        return Plan(action="off", reason="predicted sunrise SOC unavailable",
                    mode=mode, decided_at=now,
                    current_soc_pct=current_soc_pct,
                    target_sunrise_soc_pct=target,
                    sunrise_ts=sunrise_ts)

    # Counterfactual: solar/coast bridges target without our help → off.
    # (Q4: when this fires mid-session, current SOC has risen enough
    # that the rest of the night is fine; release lock-in.)
    if baseline_predicted is not None and baseline_predicted >= target:
        return Plan(
            action="off",
            reason=(f"baseline sunrise SOC {baseline_predicted:.0f}% ≥ target "
                    f"{target:.0f}%; AC not needed"),
            mode=mode, decided_at=now,
            current_soc_pct=current_soc_pct,
            predicted_sunrise_soc_pct=predicted,
            baseline_predicted_sunrise_soc_pct=baseline_predicted,
            target_sunrise_soc_pct=target,
            sunrise_ts=sunrise_ts,
        )

    # Deficit math — based on counterfactual (the floor in `forecast`
    # would otherwise mask the need).
    deficit_pct = target - baseline_predicted
    deficit_kwh = round((deficit_pct / 100.0) * capacity_wh / 1000.0, 3)
    max_charge_w = float(config.get("max_charge_w") or DEFAULT_CHARGE_W)
    import math
    # `needed_hours` originally divided deficit_wh by raw max_charge_w —
    # i.e., assumed 100% of AC input ends up stored, with no inverter
    # losses and no concurrent loads. Two corrections, both real:
    #
    #   1. Charge efficiency: the inverter + LiFePO4 charging path
    #      loses ~10% (per device, fitted by fit_charge_efficiency).
    #      Only `max_charge_w * charge_eff` actually lands in storage.
    #
    #   2. Concurrent loads + parasitic: while AC is on, loads are
    #      served from the AC supply (free), so the battery isn't
    #      draining. The DELTA per charging hour vs the baseline
    #      (battery-drains-at-load_w) is therefore:
    #          (max_charge_w − load_w) * charge_eff + load_w
    #        = max_charge_w * charge_eff + load_w * (1 − charge_eff)
    #      The `+ load_w` term reflects drain that DIDN'T happen
    #      because AC carried the load.
    #
    # When AC can't fully cover loads (max < load), DELTA collapses to
    # max_charge_w (no net charging — battery just drains less). The
    # branch below handles that case.
    #
    # On the user's flagged 1.18 kWh deficit the two formulas both
    # round up to 1 hour; the difference bites on bigger deficits where
    # under-counting can leave 1-2 hours short of target.
    charge_eff = float((baseline_forecast or forecast).get("charge_efficiency")
                       or 0.90)
    fc_hours_for_load = (baseline_forecast or forecast).get("forecast") or []
    margin_end_for_avg = sunrise_ts - SUNRISE_MARGIN_S
    window_loads = [
        float(h.get("load_w") or 0)
        for h in fc_hours_for_load
        if h.get("ts") is not None and now <= h["ts"] < margin_end_for_avg
    ]
    avg_load_w = ((sum(window_loads) / len(window_loads))
                  if window_loads else 300.0)
    if config.get("ac_input_excludes_load"):
        hourly_gain_wh = max_charge_w * charge_eff + avg_load_w
    elif max_charge_w > avg_load_w:
        hourly_gain_wh = (max_charge_w - avg_load_w) * charge_eff + avg_load_w
    else:
        hourly_gain_wh = max_charge_w
    hourly_gain_wh = max(hourly_gain_wh, 100.0)
    needed_hours = max(1, math.ceil(deficit_kwh * 1000.0 / hourly_gain_wh))

    # Build the planned-hours set. Window: [now_floor, sunrise - margin).
    # The hour ENDING at (sunrise - margin) — i.e., starting at
    # (sunrise - margin - 1h) — is mandatory: it anchors the schedule
    # against the deadline so a forecast wobble can't drop the last
    # hour of charging.
    from cost import rate_at
    margin_end_ts = sunrise_ts - SUNRISE_MARGIN_S
    mandatory_hour = margin_end_ts - 3600 if margin_end_ts > now else None
    candidates: list[tuple[int, float]] = []
    cur = (now // 3600) * 3600
    while cur < margin_end_ts:
        if not charging_unavailable and (charge_not_before_ts is None or cur >= charge_not_before_ts):
            candidates.append((cur, rate_at(cost_plan, cur, tz_offset_seconds)))
        cur += 3600

    soc_now = float(current_soc_pct) if current_soc_pct is not None else 0.0
    # The goal is SOC at sunrise, so hitting target *now* is not enough
    # while the remaining dark interval is forecast to drain below it.
    # Baseline >= target already returned above. After sunrise preserve
    # the existing current-SOC extension rule instead of chasing a past
    # forecast deficit.
    extension_active = (not charging_unavailable
                        and (charge_not_before_ts is None or now >= charge_not_before_ts)
                        and now >= margin_end_ts and (now < sunrise_ts or soc_now < target))

    if not candidates and not extension_active:
        return Plan(action="off", reason="not enough time before sunrise",
                    mode=mode, decided_at=now,
                    current_soc_pct=soc_now,
                    predicted_sunrise_soc_pct=predicted,
                    baseline_predicted_sunrise_soc_pct=baseline_predicted,
                    target_sunrise_soc_pct=target,
                    deficit_kwh=deficit_kwh,
                    sunrise_ts=sunrise_ts,
                    planned_hours=[])

    planned_hours = _pick_planned_hours(candidates, needed_hours, mandatory_hour)
    cheapest_rate = (max(rate_at(cost_plan, h, tz_offset_seconds)
                         for h in planned_hours)
                     if planned_hours else None)
    window_start = planned_hours[0] if planned_hours else None
    window_end = (planned_hours[-1] + 3600) if planned_hours else None

    now_hour = (now // 3600) * 3600
    in_planned = now_hour in planned_hours

    # Already at or above target. Don't charge UNLESS we're in a
    # planned hour for this cycle and baseline says we'll drift below
    # — overshooting now is fine (Q5: "we can overshoot, but not
    # undershoot"). The check is simpler than it sounds: if soc ≥
    # target right now AND we're not in a planned hour, off.
    #
    # Reason text distinguishes three flavors of "off":
    #   • coasting — no deficit, nothing scheduled (dead branch by
    #     here since baseline_predicted ≥ target returns earlier at
    #     line 418, kept as a defensive default).
    #   • deferred to cheaper window — current hour costs strictly
    #     more than the planned hour. Charging now would be wasteful.
    #   • deferred to deadline anchor — rates are tied (e.g., flat
    #     plan). The controller picked the latest eligible hour to
    #     "hug the deadline" and minimize drain between charge end
    #     and sunrise. Saying "cheap hour" here was misleading —
    #     no cheaper hour exists, just a deferral to reduce redrain.
    if soc_now >= target and not in_planned and not extension_active:
        if planned_hours:
            current_rate = rate_at(cost_plan, now_hour, tz_offset_seconds)
            from datetime import datetime, timedelta, timezone
            tz = timezone(timedelta(seconds=tz_offset_seconds or 0))
            hh_mm = datetime.fromtimestamp(planned_hours[0],
                                            tz=tz).strftime("%H:%M")
            saving_money = (
                current_rate is not None and cheapest_rate is not None
                and current_rate > cheapest_rate + 1e-6
            )
            if saving_money:
                why = f"cheaper window @ ${cheapest_rate:.2f}/kWh"
            else:
                why = "near sunrise to minimize drain"
            reason = (f"deferred: SOC {soc_now:.0f}% ≥ target now, "
                      f"sunrise {baseline_predicted:.0f}% < target "
                      f"{target:.0f}% — charging at {hh_mm} ({why})")
        else:
            reason = f"SOC {soc_now:.0f}% ≥ target {target:.0f}%; coasting"
        return Plan(
            action="off",
            reason=reason,
            mode=mode, decided_at=now,
            current_soc_pct=soc_now,
            predicted_sunrise_soc_pct=predicted,
            baseline_predicted_sunrise_soc_pct=baseline_predicted,
            target_sunrise_soc_pct=target,
            deficit_kwh=deficit_kwh,
            window_start=window_start, window_end=window_end,
            sunrise_ts=sunrise_ts, cheapest_rate=cheapest_rate,
            planned_hours=planned_hours,
        )

    if extension_active:
        return Plan(
            action="on",
            reason=(f"extension: baseline sunrise SOC {baseline_predicted:.1f}% "
                    f"< target {target:.0f}% — topping up before sunrise"
                    if now < sunrise_ts else
                    f"extension: SOC {soc_now:.1f}% < target {target:.0f}% "
                    "— charging until target hit"),
            mode=mode, decided_at=now,
            current_soc_pct=soc_now,
            predicted_sunrise_soc_pct=predicted,
            baseline_predicted_sunrise_soc_pct=baseline_predicted,
            target_sunrise_soc_pct=target,
            deficit_kwh=deficit_kwh,
            window_start=window_start, window_end=window_end,
            sunrise_ts=sunrise_ts, cheapest_rate=cheapest_rate,
            planned_hours=planned_hours,
            extension_active=True,
        )

    if in_planned:
        return Plan(
            action="on",
            reason=(f"charging now: deficit {deficit_pct:.0f}pp ({deficit_kwh:.1f} kWh), "
                    f"in cheap window @ ${cheapest_rate:.2f}/kWh"),
            mode=mode, decided_at=now,
            current_soc_pct=soc_now,
            predicted_sunrise_soc_pct=predicted,
            baseline_predicted_sunrise_soc_pct=baseline_predicted,
            target_sunrise_soc_pct=target,
            deficit_kwh=deficit_kwh,
            window_start=window_start, window_end=window_end,
            sunrise_ts=sunrise_ts, cheapest_rate=cheapest_rate,
            planned_hours=planned_hours,
        )

    # Between planned segments — wait.
    return Plan(
        action="off",
        reason=(f"waiting for next planned hour (deficit {deficit_pct:.0f}pp, "
                f"{len(planned_hours)} planned hour(s))"),
        mode=mode, decided_at=now,
        current_soc_pct=soc_now,
        predicted_sunrise_soc_pct=predicted,
        baseline_predicted_sunrise_soc_pct=baseline_predicted,
        target_sunrise_soc_pct=target,
        deficit_kwh=deficit_kwh,
        window_start=window_start, window_end=window_end,
        sunrise_ts=sunrise_ts, cheapest_rate=cheapest_rate,
        planned_hours=planned_hours,
    )


def commanded_on_seconds(decisions: list[dict], *, since: float, until: float) -> float:
    """Conservatively integrate successful active-mode ON/OFF commands."""
    total = 0.0
    cursor = since
    on = False
    for decision in sorted(decisions, key=lambda row: row["decided_at"]):
        stamp = float(decision["decided_at"])
        if stamp > until:
            break
        if decision.get("mode") != "active" or not decision.get("executed"):
            continue
        if decision.get("action") not in ("on", "off"):
            continue
        if stamp >= since:
            if on:
                total += stamp - cursor
            cursor = stamp
        on = decision["action"] == "on"
    if on:
        total += until - cursor
    return max(0, total)


def next_check_delay(plans: list[Plan | None], *, now: float, default: float = 300) -> float:
    deadlines = [now + default]
    for plan in plans:
        if plan is None:
            continue
        for interval in plan.planned_intervals or []:
            deadlines.extend(value for value in (interval["start"], interval["end"]) if value > now)
            if plan.action == "on" and interval["start"] <= plan.decided_at < interval["end"]:
                deadlines.append(interval["end"])
        if plan.action == "on" and plan.remaining_charge_seconds is not None:
            deadlines.append(now + max(0, plan.remaining_charge_seconds))
    return max(0.1, min(deadlines) - now)


def compute_plan(*, config: dict[str, Any], current_soc_pct: float | None,
                 forecast: dict[str, Any], cost_plan: dict[str, Any], capacity_wh: int,
                 baseline_forecast: dict[str, Any] | None = None,
                 tz_offset_seconds: int = 0, now_ts: float | None = None,
                 forecast_unavailable_reason: str | None = None,
                 charge_not_before_ts: float | None = None, charging_unavailable: bool = False,
                 elapsed_on_seconds: float = 0, committed_until_ts: float | None = None,
                 min_block_until_ts: float | None = None,
                 charging_now: bool = False) -> Plan:
    """Validate an interval-by-interval charge schedule before authorizing deferral.

    Legacy start-stamped fixtures remain readable, but their unvalidated plans
    cannot authorize live control in the server.
    """
    try:
        plan = _legacy_compute_plan(
            config=config, current_soc_pct=current_soc_pct, forecast=forecast,
            cost_plan=cost_plan, capacity_wh=capacity_wh, baseline_forecast=baseline_forecast,
            tz_offset_seconds=tz_offset_seconds, now_ts=now_ts,
            forecast_unavailable_reason=forecast_unavailable_reason,
            charge_not_before_ts=charge_not_before_ts, charging_unavailable=charging_unavailable,
        )
    except (ValueError, TypeError, OverflowError, KeyError):
        return Plan(action="skip", reason="awaiting valid forecast inputs",
                    mode=str(config.get("mode") or "off"), decided_at=int(now_ts or time.time()),
                    trajectory_validated=False, plan_feasible=False,
                    warnings=["Forecast inputs cannot be validated"])
    if plan.mode == "off" or plan.sunrise_ts is None:
        return plan
    hours = (baseline_forecast or forecast).get("forecast") or []
    if not any("duration_h" in hour for hour in hours):
        plan.trajectory_validated = False
        plan.warnings = ["Legacy forecast has no interval durations; live SOC-path validation is unavailable"]
        return plan
    budget = max(0.0, float(config.get("max_on_duration_minutes") or 480) * 60
                 - max(0.0, elapsed_on_seconds))
    plan.remaining_charge_seconds = budget
    if int(now_ts or time.time()) >= plan.sunrise_ts:
        if budget <= 0:
            plan.action = "off"
            plan.reason = "charging duration budget exhausted"
            plan.extension_active = False
        return plan
    from smart_charge_schedule import build_schedule
    try:
        result = build_schedule(
            forecast={**(baseline_forecast or forecast),
                      "ac_input_excludes_load": config.get("ac_input_excludes_load") is True,
                      "ac_supply_limit_w": config.get("ac_supply_limit_w")},
            current_soc_pct=current_soc_pct,
            capacity_wh=capacity_wh, now=int(now_ts or time.time()), sunrise=plan.sunrise_ts,
            target=plan.target_sunrise_soc_pct,
            reserve=float(_validate_config(config)["reserve_soc_pct"]),
            power_w=float(config.get("max_charge_w") or DEFAULT_CHARGE_W), budget_seconds=budget,
            cost_plan=cost_plan, tz_offset_seconds=tz_offset_seconds,
            charge_not_before_ts=charge_not_before_ts, unavailable=charging_unavailable,
            margin_seconds=SUNRISE_MARGIN_S,
            committed_until_ts=committed_until_ts,
            min_block_until_ts=min_block_until_ts,
            charging_now=charging_now,
        )
    except (ValueError, TypeError, OverflowError) as error:
        plan.action = "skip"
        plan.reason = "awaiting a complete, valid SOC trajectory"
        plan.trajectory_validated = False
        plan.plan_feasible = False
        plan.planned_hours = []
        plan.planned_intervals = []
        plan.window_start = plan.window_end = None
        plan.warnings = [str(error)]
        return plan
    for key, value in result.items():
        setattr(plan, key, value)
    return plan
