"""Algorithm advisor: routes + daily background loop.

The advisor uses Claude (extended thinking + agentic DB-query tools) to
review each device's predicted-vs-actual data once per day and surface
config suggestions / anomalies the user can apply or dismiss from the UI.

Public surface:
  - install(app, state, helpers): register /api/algorithm/* routes.
  - advisor_loop(state, helpers):  daily background-task body. Caller
                                   creates and cancels the task.

Both take an AdvisorHelpers object holding the three server-side
capacity helpers (total_capacity_wh, capacity_hints, system_soc_pct)
so this module stays decoupled from server.py — preventing the
circular import that an `from server import ...` would create.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException

import backoff as _backoff
import forecaster
import location as device_location
import settings as user_settings
import smart_charge
import solar_charge
from energy_db import BUCKET_S as _SAMPLE_BUCKET_S

log = logging.getLogger("jackery-monitor")

# Per-tool row cap on what we hand back to the model. Rows beyond it are
# dropped, but `row_count` still reports the true match count so a
# truncated answer can't be mistaken for a short one.
_MAX_TOOL_ROWS = 500
# Prediction pairs scored for the accuracy summary: about a week of hourly
# targets on a multi-day horizon (1.4 s on the 30 kWh rig's NAS, on demand).
ACCURACY_SUMMARY_PAIRS = 20000
# Cap the samples lookback: history() filters only by hours-from-now,
# so an old window would scan the entire table for a few rows.
_MAX_LOOKBACK_HOURS = 24 * 45


def _default_read_only(device_sn: str | None) -> bool:
    return False


@dataclass
class AdvisorHelpers:
    """Server-side capacity helpers the advisor reuses. Injected at
    install/loop entry so this module doesn't import server.py."""
    total_capacity_wh: Callable[[str | None, int | None], int]
    capacity_hints: Callable[[str | None], tuple[int | None, int | None]]
    system_soc_pct: Callable[[float, str | None, int | None], float]
    is_read_only: Callable[[str | None], bool] = _default_read_only
    smart_charge_config: Callable[[str], dict] = smart_charge.get_config


def _require_advisor_support(helpers: AdvisorHelpers, device_sn: str | None) -> None:
    if helpers.is_read_only(device_sn):
        raise HTTPException(501, "This device supports monitoring only; the portable algorithm advisor is unavailable")


# ---------- bundle builders ----------

async def _build_advisor_bundle(state, helpers: AdvisorHelpers,
                                device_sn: str) -> dict:
    """Gather the data Claude needs to review yesterday's algorithm
    performance for one device. Plain JSON-serialisable dict — see
    claude_advisor._format_starter_bundle for the rendering."""
    _require_advisor_support(helpers, device_sn)
    from datetime import datetime, timezone
    def _iso(ts: int | float | None) -> str:
        if ts is None:
            return "—"
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()

    dev_meta = next(
        (d for d in state.energy.list_devices()
         if d.get("device_sn") == device_sn),
        {},
    )
    main_soc = (state.last_status or {}).get("battery_percent") if state.device and state.device.device_sn == device_sn else None
    model_code = dev_meta.get("model_code")
    capacity = helpers.total_capacity_wh(device_sn, model_code)
    sys_soc = helpers.system_soc_pct(float(main_soc), device_sn, model_code) if main_soc is not None else None
    # _pack_count_for falls back to DB when the in-memory cache is
    # empty — covers cold-start / hydrate-skip / cache-wipe edge cases
    # so the bundle's pack_count CANNOT silently report 0 on a device
    # the DB knows has 5 packs.
    try:
        from server import _pack_count_for  # type: ignore
        pack_count = _pack_count_for(device_sn)
    except Exception:
        pack_count = len(state.battery_packs_by_sn.get(device_sn, []))

    cfg = helpers.smart_charge_config(device_sn)

    # Per-device fitted drain coefficients — let Claude see what the
    # simulator is actually using. Hybrid model:
    #   drain_w = parasitic_w + load_w * (1 + inverter_overhead_pct)
    # Both surfaced; advisor should reason about them together when
    # diagnosing load-accuracy gaps.
    fitted_parasitic_w: float | None = None
    fitted_overhead_pct: float | None = None
    fitted_drain_n: int = 0
    drain_calibration = None
    main_wh = forecaster.battery_capacity_wh(model_code)
    pack_wh = forecaster.expansion_pack_capacity_wh(model_code)
    try:
        # Pass capacity hints so db.history populates system_soc on
        # multi-pack rigs. Without them fit_drain_model silently falls
        # back to integer battery_pct (1pp quantization) and produces
        # a ~400W inflated parasitic — bisected 2026-05-12 to this
        # missing hint; mirrors the canonical call in build_forecast.
        ehist = state.energy.history(
            device_sn, hours=14 * 24, bucket_s=3600,
            main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
            include_calibration=True,
        )
        # pack_count already resolved above via _pack_count_for. Pass it
        # to fit_drain_model so the per-pack BMS baseline is correctly
        # subtracted during the fit.
        fitted_parasitic_w, fitted_overhead_pct, fitted_drain_n = (
            forecaster.fit_drain_model(ehist, capacity, pack_count=pack_count)
        )
        drain_calibration = forecaster.fit_system_residual(
            ehist, capacity, pack_count=pack_count, overhead_pct=fitted_overhead_pct,
            now_ts=time.time(), utc_offset_seconds=device_location.get_tz_offset() or 0,
        )
    except Exception as e:
        log.debug("advisor: drain model fit failed: %s", e)

    effective_baseline = (fitted_parasitic_w or 0) + forecaster.per_pack_baseline_w(pack_count)
    if drain_calibration and sys_soc is not None:
        for band in drain_calibration["soc_bands"]:
            if band["min_soc"] <= sys_soc <= band["max_soc"]:
                effective_baseline = band["baseline_w"]
                break

    # Compute both legacy 14d-all and a post-fix slice gated on the
    # forecaster's last breaking-change cutoff, mirroring
    # /api/forecast/accuracy. The post-fix slice is what the advisor
    # should reason from; the legacy summary is kept for continuity.
    try:
        from server import FORECASTER_BREAKING_CHANGE_TS  # type: ignore
    except Exception:
        # Deferred / fallback path — server.py imports this module at
        # load time, so a top-level import would cycle. Read the same
        # env var with the same default as server.py:103.
        import os as _os
        FORECASTER_BREAKING_CHANGE_TS = int(
            _os.environ.get("JACKERY_FORECASTER_CUTOFF_TS", "1778099869")
        )

    def _bucket(samples) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for s in samples:
            h = s["lead_time_h"]
            bucket = "≤6h" if h <= 6 else "≤24h" if h <= 24 else "≤72h" if h <= 72 else ">72h"
            b = out.setdefault(bucket, {"n": 0, "sum_err": 0.0, "sum_signed": 0.0})
            b["n"] += 1
            b["sum_err"] += s["error"]
            b["sum_signed"] += float(s["predicted_soc"]) - float(s["actual_soc"])
        for b in out.values():
            b["mae"] = round(b["sum_err"] / b["n"], 2) if b["n"] else 0
            b["bias_pp"] = round(b["sum_signed"] / b["n"], 2) if b["n"] else 0
            del b["sum_err"]
            del b["sum_signed"]
        return out

    accuracy_summary: dict[str, dict[str, float]] = {}
    accuracy_summary_post_fix: dict[str, dict[str, float]] = {}
    accuracy_excluded_grid_charge = 0
    accuracy_window_h = 0
    try:
        # The default 500 most-recent pairs span only ~4 h of targets on an
        # hourly forecast with a multi-day horizon, so the summary asks for
        # enough pairs to cover about a week.
        samples_acc = state.energy.prediction_accuracy(
            device_sn,
            limit=ACCURACY_SUMMARY_PAIRS,
            main_capacity_wh=main_wh,
            pack_capacity_wh=pack_wh,
        )
        if samples_acc:
            targets = [s["target"] for s in samples_acc]
            accuracy_window_h = round((max(targets) - min(targets)) / 3600)
        # The stored forecast is the no-charge baseline. Pairs with grid
        # charging between forecast and target score the charging, not the
        # model (36-48pp "MAE" on 2026-11-20 with 5-11 kWh/day charged), so
        # only charge-free pairs are summarised.
        charge_free = [s for s in samples_acc if s.get("charge_free", True)]
        accuracy_excluded_grid_charge = len(samples_acc) - len(charge_free)
        accuracy_summary = _bucket(charge_free)
        accuracy_summary_post_fix = _bucket(
            [s for s in charge_free
             if (s.get("made_at") or 0) >= FORECASTER_BREAKING_CHANGE_TS]
        )
    except Exception as e:
        log.debug("advisor: accuracy summary failed: %s", e)

    # Last 24h hourly history (energy_db.history with 1h buckets).
    # IMPORTANT: report the *integrated* W = Wh-per-hour for power
    # fields, not AVG(last_w) which is the average of instantaneous
    # samples. The latter biases low when brief high-load spikes
    # happen between polls (we'd see idle in most samples). The
    # integrated value is the true average power for the hour and
    # what reconciles with SOC drain.
    recent_samples = []
    try:
        for h in state.energy.history(device_sn, hours=24, bucket_s=3600):
            recent_samples.append({
                "hour": _iso(h["ts"]),
                "soc": h.get("battery_pct"),
                # Wh accumulated per 1h bucket → average W during that hour.
                "input_w_avg": int(h.get("input_wh") or 0),
                "output_w_avg": int(h.get("output_wh") or 0),
                "solar_w_avg": int(h.get("solar_wh") or 0),
                "ac_input_w_avg": int(h.get("ac_input_wh") or 0),
                # Also include instantaneous values for comparison —
                # divergence between _avg and _instant reveals brief
                # spikes the poller missed.
                "input_w_instant": h.get("input_w"),
                "output_w_instant": h.get("output_w"),
            })
    except Exception as e:
        log.debug("advisor: samples bundle failed: %s", e)

    # Last 24h weather observations.
    recent_weather = []
    try:
        since = int(time.time()) - 24 * 3600
        for w in state.energy.list_weather_observations(since_ts=since, limit=48):
            recent_weather.append({
                "hour": _iso(w["ts"]),
                "ghi_w_m2": w.get("ghi_w_m2"),
                "cloud_cover_pct": w.get("cloud_cover_pct"),
            })
    except Exception as e:
        log.debug("advisor: weather bundle failed: %s", e)

    # Predicted-vs-actual pairs from the last 48h target window — the
    # raw signal Claude needs to diagnose where the model is missing.
    # `made_iso` is included so Claude can correlate each row to the
    # `recent_code_changes` timestamps and ignore pre-fix predictions.
    recent_predictions = []
    try:
        cutoff = time.time() - 48 * 3600
        for p in state.energy.prediction_accuracy(
            device_sn,
            main_capacity_wh=main_wh,
            pack_capacity_wh=pack_wh,
        ):
            if p.get("target", 0) < cutoff:
                continue
            recent_predictions.append({
                "made_iso": _iso(p.get("made_at")),
                "target_iso": _iso(p["target"]),
                "lead_h": p["lead_time_h"],
                "predicted_soc": round(p["predicted_soc"], 1),
                "actual_soc": round(p["actual_soc"], 1),
                "error": round(p["error"], 1),
                "grid_charge_wh": p.get("grid_charge_wh"),
            })
        # Cap at most 60 rows so we don't blow the prompt budget.
        recent_predictions = recent_predictions[:60]
    except Exception as e:
        log.debug("advisor: predictions bundle failed: %s", e)

    # Smart-charge decisions joined to actuals.
    recent_decisions = []
    try:
        for d in state.energy.smart_charge_analytics(
            device_sn, days=7,
            main_capacity_wh=main_wh,
            pack_capacity_wh=pack_wh,
        ):
            recent_decisions.append({
                "decided_iso": _iso(d.get("decided_at")),
                "action": d.get("action"),
                "mode": d.get("mode"),
                "executed": d.get("executed"),
                "predicted_sunrise_soc_pct": d.get("predicted_sunrise_soc_pct"),
                "baseline_predicted_sunrise_soc_pct": d.get("baseline_predicted_sunrise_soc_pct"),
                "actual_sunrise_soc_pct": d.get("actual_sunrise_soc_pct"),
                "target_sunrise_soc_pct": d.get("target_sunrise_soc_pct"),
                "reason": d.get("reason"),
            })
    except Exception as e:
        log.debug("advisor: decisions bundle failed: %s", e)

    recent_control_history = {}
    try:
        now = int(time.time())
        recent_control_history = state.energy.control_history(
            device_sn, now - 48 * 3600, now + 1, limit=20,
        )
        for stream in recent_control_history.values():
            for row in stream["rows"]:
                for key in ("decided_at", "fired_at", "sunrise_ts"):
                    if key in row:
                        row[key] = _iso(row[key]) if row[key] is not None else None
    except Exception as e:
        log.debug("advisor: control history bundle failed: %s", e)

    return {
        "window_label": f"last 48h ending {datetime.now().isoformat(timespec='minutes')}",
        "device_label": dev_meta.get("name") or "Jackery",
        "device_sn": device_sn,
        "capacity_wh": capacity,
        "pack_count": pack_count,
        "main_soc_pct": main_soc,
        "system_soc_pct": round(sys_soc, 1) if sys_soc is not None else None,
        "smart_charge_config": cfg,
        "solar_charge_config": solar_charge.get_config(device_sn),
        "balance_spread_trigger_pp": solar_charge.get_config(device_sn).get(
            "balance_spread_trigger_pp"),
        # Hybrid drain model: surface both terms so the advisor can
        # reason about parasitic baseline vs throughput-scaled overhead
        # separately. `fitted_idle_overhead_w` keeps its old name for
        # back-compat in the narrator/UI but now holds the parasitic_w
        # term directly (the right interpretation all along).
        "fitted_parasitic_w": (round(fitted_parasitic_w, 1)
                               if fitted_parasitic_w is not None else None),
        "fitted_inverter_overhead_pct": (round(fitted_overhead_pct, 4)
                                         if fitted_overhead_pct is not None else None),
        "fitted_drain_n_windows": fitted_drain_n,
        "per_pack_baseline_w": forecaster.PER_PACK_BASELINE_W,
        "pack_baseline_w": round(forecaster.per_pack_baseline_w(pack_count), 1),
        "pack_baseline_applied_w": None if drain_calibration else round(forecaster.per_pack_baseline_w(pack_count), 1),
        "drain_calibration": drain_calibration or {"source": "legacy_priors", "n_runs": 0},
        "effective_parasitic_w": round(effective_baseline, 1),
        # Legacy alias — kept so older narrator code doesn't break, but now
        # holds the EFFECTIVE figure (main + pack) since callers comparing
        # against empirical observations want the full baseline.
        "fitted_idle_overhead_w": (
            round(effective_baseline, 1)
            if fitted_parasitic_w is not None else None
        ),
        "fitted_idle_overhead_n_windows": fitted_drain_n,
        # `forecast_accuracy_summary` (no suffix) is the PRIMARY headline
        # the advisor should reason from: post-fix predictions only,
        # made_at >= forecaster_cutoff_ts. The `_all_time` field is kept
        # for historical context but should NOT drive recommendations —
        # it mixes pre- and post-fix predictions and is dragged down by
        # stale rows from older buggy code. Without this primary/legacy
        # split the advisor was citing 36-48pp long-lead MAE as
        # "current performance" when post-fix MAE is actually 8-15pp.
        "forecast_accuracy_summary": accuracy_summary_post_fix,
        "forecast_accuracy_summary_all_time": accuracy_summary,
        "forecast_accuracy_excluded_grid_charge_n": accuracy_excluded_grid_charge,
        "forecast_accuracy_window_h": accuracy_window_h,
        "forecaster_cutoff_ts": FORECASTER_BREAKING_CHANGE_TS,
        "forecaster_cutoff_iso": _iso(FORECASTER_BREAKING_CHANGE_TS),
        "recent_samples": recent_samples,
        "recent_weather": recent_weather,
        "recent_predictions": recent_predictions,
        "recent_decisions": recent_decisions,
        "recent_control_history": recent_control_history,
        # Hand-maintained list of recent fixes that change the meaning of
        # historical data. The advisor sees a 48h window, so every fix
        # less than 48h old has stale data on both sides of it; without
        # this hint Claude re-flags bugs we just shipped. Each entry
        # tells Claude "data older than `ts` was generated by buggy
        # code; don't bill the current code for it." Update by hand
        # when a fix touches forecaster / smart-charge / load model.
        # Keep in chronological order and prune entries older than ~7
        # days (they fall out of all advisor windows by then).
        "recent_code_changes": _recent_code_changes(),
    }


def _recent_code_changes() -> list[dict[str, Any]]:
    """Return the rolling list of fixes the advisor needs to know about
    when interpreting historical samples / predictions / decisions."""
    return [
        {
            "ts_iso": "2026-12-21T17:30:00+00:00",
            "subsystem": "forecaster/weather",
            "summary": (
                "WEATHER INPUT IS A TWO-MODEL MEAN. The sunlight rows the "
                "solar forecast fits and forecasts from (GHI, direct, "
                "diffuse, cloud cover) are now, hour by hour, the mean of "
                "ECMWF IFS 0.25 and NOAA's National Blend of Models (NBM) "
                "wherever both have the hour: the 14 past days and about "
                "the next 34 hours, since NBM's radiation stops about 36 h "
                "after each run. Later hours, and every hour while NBM is "
                "unavailable, are ECMWF alone, so expect a small step at "
                "the NBM horizon (usually tomorrow evening). Snapshot "
                "weather.model reads 'ecmwf_ifs025+ncep_nbm_conus' when "
                "the mean was used, 'ecmwf_ifs025' when NBM was not, "
                "'best_match' when ECMWF failed (Open-Meteo's default, "
                "as before) and null when the forecast came from storage "
                "during an outage. Each "
                "weather_observations / weather_forecast row now records "
                "its source in `model` (query_weather shows it); older rows "
                "are null: Open-Meteo's default before 2026-11-27, ECMWF "
                "after. Why: replayed over 2026-05-12..12-20 as issued, the "
                "rest-of-day solar miss fell 6.6 -> 6.1% at 08:00 and "
                "7.4 -> 6.6% at noon, day-ahead unchanged. Fog and late "
                "clearings that every model misses (2026-12-15, 12-20) "
                "are unchanged; do not read a cloudy-day miss as a "
                "regression of this change."
            ),
        },
        {
            "ts_iso": "2026-12-13T22:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "SOLAR HOUR-OF-DAY SHAPE (model.diurnal_shape) is fitted "
                "differently. Each local hour's factor is still a median of "
                "measured / (k * irradiance) over the 14-day history, but a "
                "weighted one: a sample's weight halves every 4 days of age "
                "and scales with the share of its irradiance that was direct "
                "sun (direct / (direct + solar_diffuse_ratio * diffuse), "
                "floor 0.05; direct / GHI while the single GHI coefficient "
                "is in use). The pull toward 1.0 is 1 pseudo-sample (was "
                "4), hours down to 10 W/m2 are learned (was 50, so the last "
                "daylight hour of a winter day stayed at 1.0), and an hour "
                "without a full set of minute readings (the hour still "
                "running, or one with a gap) is left out. Why: on the clear "
                "days 2026-12-05..12 the 08:00 forecast was 2-9% high (+0.7 "
                "kWh/day), all of it from 14:00 local (1.55 kWh forecast vs "
                "0.87 actual for 14:00-17:00). The afternoon shadow arrives "
                "about an hour earlier than in early November and the old "
                "factors trailed it (14h 0.81 used vs 0.50 measured, 15h "
                "0.59 vs 0.29, 16h 1.00 vs 0.36). Snapshots before this "
                "deploy carry the old factors; do not read their afternoon "
                "solar as the model's current behaviour. Replayed over "
                "2026-05-12..12-12 with the weather as later recorded, the "
                "hourly solar miss fell from 14.1% to 12.7% of production "
                "and no month's hourly miss got worse. HOW TO READ THE NEW "
                "FACTORS: they move faster than before, and a change of "
                "over 20% from one day to the next is normal. The direct "
                "share is the weather service's own figure, so an hour it "
                "reported as direct sun while the site was overcast counts "
                "in full and reads like shade: a midday factor well under "
                "1.0 right after such days is a weather-feed artefact, not "
                "a shadow, and it goes at the first fit after a clear day "
                "(replayed 2026-12-02: 13h 0.48, next day 0.90; that clear "
                "day was forecast 15% low). SAME-DAY CHECKS "
                "(solar_intraday_calibration: shortfall, surplus and the "
                "ordinary scale) hold today's finished hours against "
                "factors fitted WITHOUT today's rows, which are not stored; "
                "for hours already past today they can differ from "
                "model.diurnal_shape, which has absorbed those hours. For "
                "the hours ahead the two are the same. NOT changed: cloudy "
                "days. Since the ECMWF switch the non-clear days missed by "
                "-1%, -74%, +40%, +63%, +33%, +40% (2026-11-28..12-04). The "
                "conversion is right when the irradiance is (measured / "
                "model 0.99 on clear hours); the weather input is what "
                "misses. weather_observations cannot arbitrate: it is the "
                "same service's first value for the hour, not a "
                "measurement. The same-day correction's battery gate "
                "(system and main unit <= 70%) was replayed with looser "
                "limits over 30 days and left alone (10 forecasts better, 3 "
                "worse, total error unchanged). BATTERY TAPER: measured in "
                "minute data over 28 full-battery days (May-October), solar "
                "input is not tapered as the battery fills. It stayed at "
                "the clear-day level until the units read 100 and then fell "
                "to zero within about two minutes; a main unit at 99% with "
                "packs below full took full power. A low solar hour at main "
                "99% is cloud, not a full battery. This replaces the taper "
                "explanation in the 2026-05-08 and 2026-05-10 notes below "
                "('BMS tapers near full', 'well before 80%'); the 70% gates "
                "on the fits stay because loosening them showed no gain."
            ),
        },
        {
            "ts_iso": "2026-12-05T08:30:00+00:00",
            "subsystem": "smart_charge/solar_charge",
            "summary": (
                "PERIODIC FULL CHARGE, round 4. Switching smart charge from "
                "active to test mode or off in the middle of the full charge's "
                "own run ends the run and sends its grid plug one OFF, "
                "recorded as an active-mode decision ('full charge ended: grid "
                "charging left automatic mode, ...'); the car is free once it "
                "is confirmed. Not confirmed (or no plug answered): the car "
                "stays held while the last executed grid command is ON, with "
                "no week's limit, the reason says the grid plug is still on, "
                "and 'Grid plug did not switch off' fires 30 minutes later. A "
                "run handed over to the planner keeps the week's wait. The "
                "charge check's 'solar' status during a run now needs system "
                "SOC >= 95% or panels at least the stored charging power; "
                "weaker sun further from full is 'not_charging'. An ended run "
                "whose OFF was never sent alerts from its give-up or full "
                "moment; an ON confirmed after a hand-over clears "
                "off_pending_since."
            ),
        },
        {
            "ts_iso": "2026-12-05T07:30:00+00:00",
            "subsystem": "smart_charge/solar_charge",
            "summary": (
                "PERIODIC FULL CHARGE, round 3. After a laundry or manual hold "
                "the safety bound now grows only by 1.5x the hours the hold "
                "drained (run held_need_h at the hold's start against the need "
                "at its end); holds that drain nothing add nothing, so a run "
                "that cannot reach 100% still gives up. An ended run whose OFF "
                "the plug does not confirm (hand-overs included) stamps "
                "off_pending_since; 'Grid plug did not switch off' counts 30 "
                "minutes from it. Switching smart charge to test mode or off, "
                "or removing its plug, in the middle of a run keeps the car "
                "held while the last executed grid command is ON, at most "
                "balance_max_window_days (reasons 'full charge cut short with "
                "the grid plug on'); test mode still switches nothing. The "
                "history scan carries the charger's last 200 W draw across "
                "scans, so a slow top-off is found as a full scan finds it. "
                "Stops because the pack readings went missing are titled "
                "'100% could not be confirmed (pack readings missing)'. "
                "During a full charge's run, AC input at 0 W while the panels "
                "give over 150 W is charge_verification status 'solar' "
                "(expected: the sun covers what the battery takes), not "
                "'not_charging'."
            ),
        },
        {
            "ts_iso": "2026-12-05T06:00:00+00:00",
            "subsystem": "smart_charge/solar_charge",
            "summary": (
                "PERIODIC FULL CHARGE, round 2. With full_charge_enabled ON it "
                "REPLACES the excess-solar controller's own balance rule "
                "(balance_every_days, balance_spread_trigger_pp and its stall "
                "window hold nothing; car-diversion reasons starting 'pack-"
                "balance window' only appear with it OFF). Test mode is a dry "
                "run: reasons say 'would charge to 100% from ...', no run, no "
                "plug, no car hold. A run that reaches its safety bound while "
                "the planner wants to charge keeps the plug on as one run "
                "('...; grid charging carries on as planned'); otherwise it "
                "switches off, re-sending the OFF until confirmed, and the car "
                "waits for that OFF. After any full-charge OFF the planner "
                "starts no charge for an hour (charge_not_before_ts). After a "
                "laundry or manual hold the bound is re-based on what is left "
                "to charge. A run whose pack readings stopped ends once the "
                "battery takes under 50 W for 20 minutes ('the packs have not "
                "reported since ..., so 100% could not be confirmed'). The "
                "20-minute BMS-finished rule now also needs 200 W or more "
                "earlier in the same grid-on span. A manual hold left on "
                "releases the car after balance_max_window_days of the due "
                "period."
            ),
        },
        {
            "ts_iso": "2026-12-04T22:00:00+00:00",
            "subsystem": "smart_charge/solar_charge",
            "summary": (
                "PERIODIC FULL CHARGE (full_charge.py), off by default: "
                "smart-charge config full_charge_enabled and "
                "full_charge_every_months (1-12, default 3). The battery "
                "counts as full when the main unit AND every pack read 100% "
                "(each pack seen in the day before needs a reading within "
                "10 minutes; main alone is never full on a unit that had "
                "packs that week), or when, with the smart-charge plug "
                "commanded on, main and every pack stay at 99% or more while "
                "the unit takes under 50 W in all (grid and sun) for 20 "
                "minutes. Due at the last full + N calendar months in the "
                "device's time zone. While due: excess-solar diversion is "
                "held OFF through the balance window, with reasons starting "
                "'full charge' (at most balance_max_window_days of each due "
                "period when no grid run can happen: smart charge off, test "
                "mode or no plug); if the no-grid forecast reaches 100% within "
                "36 h and stays there for the top-off allowance the plan "
                "waits for the sun once, otherwise ONE grid run, started so "
                "that (with the drain while it waits) it ends at the next "
                "sunrise, or at once, charges until full, outside "
                "max_on_duration_minutes (the budget then counts from that "
                "run's end). Decision reasons start 'full charge:' while it "
                "has the plug and 'full charge done' when it switches off at "
                "full; the car stays held until that OFF is confirmed. A "
                "laundry or manual hold pauses it and its time does not "
                "count toward the safety bound: 36 h, or 1.5x the estimate "
                "but at least 8 h beyond it, of charging without full stops "
                "it ('could not reach 100%'), retried 7 days later. A learned "
                "charge ceiling under 100% sends it to the grid. Decision "
                "snapshots carry a full_charge block. Long ON runs and grid "
                "charging at peak rates during a full charge are this "
                "feature, not a planner fault; car-diversion OFF decisions "
                "naming 'full charge' are deliberate."
            ),
        },
        {
            "ts_iso": "2026-12-02T06:20:00+00:00",
            "subsystem": "smart_charge",
            "summary": (
                "A STARTED CHARGE IS ONE RUN. Each replan sizes the plan "
                "afresh, and for the block bought before midnight it took any "
                "surplus from the front; with a charge already running that "
                "meant plug OFF for a few minutes and ON again (on 19:29, off "
                "19:59, on 20:09 on 1 Dec). Now, while a charge runs, a pause "
                "shorter than 60 minutes is charged through. Up to the same "
                "minutes come off the end of the run instead, in 5-minute "
                "steps and only while the reserve and sunrise target still "
                "hold, so the overnight block can end a little before "
                "sunrise. The reason 'staying on through a pause shorter than "
                "an hour' appears only when the pause would have begun at "
                "once; when the minimum run or a committed interval already "
                "covers 'now', the reason stays 'protecting reserve and "
                "sunrise target'. The 45-minute minimum run now applies at "
                "every tariff and also once the target is covered ('finishing "
                "the minimum run'); before, it applied only in the cheapest "
                "tariff tier and ended as soon as the forecast said covered. "
                "A run is still cut short by an appliance or manual hold, the "
                "duration budget, a full battery, minutes when the home takes "
                "the whole outlet, and sunrise. A charge in progress is "
                "remembered for 20 minutes without an executed plug command "
                "(it was 10, so one tick that executed nothing made the next "
                "plan forget it). Runs shorter than 45 minutes before this "
                "date are the old behaviour. Not covered: a pause planned at "
                "an hour or more can still turn out shorter when a later "
                "replan moves the next start earlier."
            ),
        },
        {
            "ts_iso": "2026-12-01T05:00:00+00:00",
            "subsystem": "forecast_health",
            "summary": (
                "FORECAST HEALTH: GRID CREDIT. The daily forecast-error "
                "figures (error_day_points, error_next_points, model_points) "
                "remove what grid charging did before comparing. For any "
                "hour with more than 50 Wh of AC input the whole hour of "
                "home use was credited to the grid; it is now only the home "
                "use the grid carried in the charging minutes (grid_wh - "
                "ac_input_wh on the hourly row). On a unit whose AC input "
                "includes the home nothing is added, which understates the "
                "grid's help there by about a fifth of the home use while "
                "charging; the figures are approximate either way (standby "
                "draw during charging is not credited). On 20-26 Nov the old rule moved "
                "the next-morning error by +1 to +5 points a day, making a "
                "forecast that ran low look less low. Figures computed "
                "before this change are not comparable with later ones."
            ),
        },
        {
            "ts_iso": "2026-12-01T03:30:00+00:00",
            "subsystem": "lg_interlock/alerts",
            "summary": (
                "LAUNDRY COUNTDOWN REVISED UPWARD. Before this, every time an "
                "appliance raised its remaining time (a dryer extending its "
                "cycle, 6 -> 16 min) lg_protection.timing_uncertain was true "
                "for one decision, and that decision's schedule_projection "
                "shows no charging until sunrise (plan_feasible false, "
                "scheduled_min_soc_pct near zero). Those single-decision flips "
                "are artefacts, not real reserve risks; 2026-11-30 between "
                "16:34 and 18:28 Pacific has eight. Now a value held or "
                "revised upward in the same phase keeps countdown evidence "
                "that is at most 120 s old. Alerts: reserve_risk is sent only "
                "after the risk has lasted 5 minutes. Any alert is sent again "
                "only after its condition has been clear for 30 minutes, or "
                "has come back and stayed 30 minutes; inverter_trip is the "
                "exception and reports every trip (six identical reserve_risk "
                "alerts went out that evening)."
            ),
        },
        {
            "ts_iso": "2026-11-30T00:00:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "SAME-DAY SOLAR SURPLUS. When the last two complete hours both "
                "made at least 1.5x the estimate, solar_intraday_calibration "
                "has reason='severe_site_surplus' and a 'surplus' block: "
                "clearness (measured over the best that hour of day made in "
                "the last 14 days, the lower of the two hours) and "
                "hour_best_w. Each remaining hour today is raised part of the "
                "way from the weather-based figure to clearness * "
                "hour_best_w: weight 0.8 for the first hour, x0.8 per hour "
                "after; never lowered; tomorrow untouched. Before this the "
                "same-day adjustment ignored hours over 2x the estimate and "
                "could add at most 20% (2026-11-29: forecast 100% cloud, "
                "panels at 5x the estimate until 1 PM)."
            ),
        },
        {
            "ts_iso": "2026-11-27T20:30:00+00:00",
            "subsystem": "forecaster/smart_charge",
            "summary": (
                "FORECAST AND SCHEDULER REWORK (PRs #66-#71). Forecasts and "
                "decisions before this timestamp were made by different code; "
                "do not bill the current code for them. (1) SOLAR is "
                "k * (direct + solar_diffuse_ratio * diffuse) * diurnal_shape "
                "when split weather is available (solar_model="
                "'direct_diffuse'), plain k * GHI otherwise. (2) SURPLUS "
                "HOURS: charge_efficiency is fitted as stored / (input - "
                "output), so it already holds standby and inverter losses of "
                "a charging hour; the simulator now nets a surplus hour "
                "against metered output_w instead of the full load_w, which "
                "had counted about 350W twice. (3) STANDBY: the fixed "
                "50W + 60W-per-pack prior is replaced by night_standby_w, the "
                "upper quartile of clean night runs of 4h+ over 14 days at "
                "any SOC (228W when shipped; 131 runs over 7 months gave a "
                "median of 183W). (4) SELF-CORRECTION: model_correction "
                "{sun_w, night_w} is the median measured-minus-modelled "
                "battery power from replaying 14 days of real solar and "
                "output through the model; it is added to every forecast "
                "hour as model_correction_w (cap 300W). While night_w exists "
                "the SOC-band drain calibration is set aside "
                "(drain_calibration.superseded_by='model_correction'); do "
                "not flag the empty soc_bands. (5) HOME USE: with 21+ days "
                "of hourly history the per-hour median profile is replaced "
                "by home_use: a conditional average over past days (blended "
                "toward the same weekday; for the rest of today only over "
                "days in the same state, heavy block started or not). Car "
                "charging is credited only with draw above the plug-off "
                "level, because the car plug has no meter and is often on "
                "with a full car; the old full-rating subtraction left the "
                "learned profile about 100W low. This closes the "
                "2026-08-31T18:05 item: the standby correction and the "
                "home-use correction have now landed together. (6) "
                "SCHEDULER: overnight charging is kept as one run (the plan "
                "no longer drops the piece starting now), an idle plug stays "
                "off within 1 point under the sunrise target and a running "
                "charge continues to 1 point above it, and energy the "
                "overnight hours cannot supply is placed as late as possible "
                "instead of at dawn. Short repeated ON runs and 45-minute "
                "dawn charges before this timestamp are the old behaviour. "
                "(7) DRIFT CHECK: /api/forecast/health compares the 8 AM "
                "forecast with the level at 5 PM and 7 AM next day and "
                "reports status ok/drifting/learning with solar, home and "
                "model shares. Backtest over 192 days: battery-model error "
                "at the next 7 AM went from -20 to about -2 points. Known "
                "open items: the solar estimate is now the largest error; "
                "the baseline forecast does not include car charging the "
                "solar-charge controller may start at night."
            ),
        },
        {
            "ts_iso": "2026-11-20T19:00:00+00:00",
            "subsystem": "advisor/smart_charge",
            "summary": (
                "FORECAST ACCURACY is now summarised only over prediction "
                "pairs with no grid charging between made_at and target "
                "(grid_charge_wh < 50). The stored forecast is the no-charge "
                "baseline, so the earlier 36-48pp long-lead MAE measured "
                "5-11 kWh/day of grid charging, not model error. It also "
                "scored only the 500 newest pairs (~4 h of targets, not 14 "
                "days); it now scores 20000 (about a week) and states the "
                "window and signed bias. Replayed on 2026-11-20: charge-free "
                "<=6h n=517 MAE 2.4pp bias -0.5pp; <=24h n=278 MAE 11.5pp "
                "bias -9.4pp (forecast too low). Excluded pairs are counted; "
                "an absent lead bucket means no charge-free evidence, not "
                "good or bad accuracy. MINIMUM CHARGE BLOCK: "
                "a started ON run is held 45 min while the current rate is "
                "the cheapest remaining tier and the target is not already "
                "covered. Before this, off-peak top-ups ended with their "
                "15-minute nowcast slot and restarted minutes later (20 of "
                "34 ON runs <= 15 min). Peak-rate reserve bursts are "
                "unchanged and may still be 15 min by design."
            ),
        },
        {
            "ts_iso": "2026-11-19T19:01:00+00:00",
            "subsystem": "smart_charge/reconciliation",
            "summary": (
                "CHARGE VERIFICATION: executed=True used to mean only that "
                "the Kasa call did not raise. The plug read-back is now "
                "stored (input_snapshot.actuation), a contradicted command "
                "is executed=False, and every active tick records "
                "charge_verification (idle/pending/charging/not_charging/"
                "telemetry_unavailable) for the open ON run; not_charging "
                "re-reads the plug and warns once per run. The 2026-11-18 "
                "ON-without-AC intervals (15:01 and 23:09 UTC) predate this; "
                "their physical cause is undetermined and the two units do "
                "not share a circuit. CUMULATIVE RECONCILIATION: a ~2h "
                "SOC/power check (energy_reconciliation_cumulative) now "
                "catches slow same-signed drift the 15-30 min check allows, "
                "and auto-excludes intervals where SOC fell MORE than "
                "modeled from drain learning. 2026-11-18 06:00-08:15 UTC "
                "(packs' SOC fell ~2.3x faster than their metered output; "
                "likely BMS SOC re-estimation) is excluded manually. Do NOT "
                "re-file either 2026-11-18 anomaly."
            ),
        },
        {
            "ts_iso": "2026-09-23T17:30:00+00:00",
            "subsystem": "forecaster/advisor",
            "summary": (
                "Open-Meteo hourly GHI is the mean of the PRECEDING hour. "
                "Solar fitting and the diurnal shape now pair it with the "
                "same telemetry interval; forecasts use the interval's "
                "start for local-hour load/solar profiles and simulate only "
                "the remaining fraction of the first hour. Sunrise is the "
                "start of the first sunlit interval. Before this deploy, "
                "hourly weather comparisons and top-of-hour forecast jumps "
                "were misleading. A simultaneous pack SOC spread below the "
                "configured balance trigger with zero errors and an "
                "improving trend is monitoring context, not an anomaly."
            ),
        },
        {
            "ts_iso": "2026-08-31T18:00:00+00:00",
            "subsystem": "advisor-tools",
            "summary": (
                "FALSE-ANOMALY FIX — 'sub-hour telemetry is incomplete' was an "
                "artifact of THIS TOOL, not the data. The samples table is "
                "complete at 60s resolution (20155/20160 buckets over 14 days, "
                "uniform 60s spacing). Two defects fixed in query_samples: (a) "
                "the integrated averages were hardcoded to null unless "
                "bucket_s==3600, so every sub-hour query looked empty — they "
                "are now computed as bucket_wh / (bucket_s/3600) at ANY "
                "resolution; (b) the lookback was sized from the window's "
                "DURATION while history() looks back from NOW, so any window "
                "older than its own length was clipped to zero rows — that is "
                "why overnight 5/15-minute queries 'returned no rows'. "
                "Responses now carry bucket_s / returned_rows / "
                "expected_buckets / lookback_clamped. Do not report missing "
                "sub-hour telemetry again without first comparing "
                "returned_rows to expected_buckets."
            ),
        },
        {
            "ts_iso": "2026-08-31T18:05:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "DRAIN MODEL — the 2026-08-27 'short-horizon drain too "
                "aggressive' WARN is CONFIRMED and root-caused; the fix is "
                "deliberately NOT yet shipped. fit_drain_model returns only "
                "n_windows=2 on 14d (min 5): its start-SOC>=85% gate rejects "
                "96.7% of candidate pairs on this rig, and a sub-1.0 free-OLS "
                "slope makes it discard even a good 30d fit, so it falls back "
                "to priors (50W, 10%) with a hardcoded 5x60=300W pack baseline "
                "stacked on top => a 350W constant. Measured over 30d of night "
                "hours the physically-admissible model is 218-272W + 1.0*load "
                "(overhead ~0%, NOT 10%), so it over-predicts quiet-night "
                "drain by 200-400W and under-predicts busy nights by "
                "700-1000W. The correction is HELD because alone it flips the "
                "10h overnight bias from conservative to +6pp optimistic "
                "(19/19 replayed nights rosier) and clears the "
                "cloudy-tomorrow guard added after the 2026-07-12 incident: "
                "the 350W constant was accidentally compensating for "
                "fit_load_profile's trimmed-median under-prediction of busy "
                "nights (536W predicted vs 1374-1489W actual). Both must land "
                "together. Do NOT re-file this as a new anomaly and do NOT "
                "recommend raising PER_PACK_BASELINE_W."
            ),
        },
        {
            "ts_iso": "2026-08-31T18:10:00+00:00",
            "subsystem": "solar_charge",
            "summary": (
                "PACK IMBALANCE — the 2026-08-27 imbalance WARN is real and "
                "now has a controller response. True instantaneous inter-pack "
                "spread (max-min WITHIN one snapshot; do NOT compute it as a "
                "daily MIN/MAX, which conflates intraday SOC swings with "
                "imbalance) climbed monotonically from ~3pp just after the "
                "08-05 full charge to 33pp by 08-31. Every historical full "
                "charge reset it to 3-8pp, so this is a balance-charge deficit "
                "rather than proven pack failure. The pack-balance window now "
                "also triggers on live spread >= balance_spread_trigger_pp "
                "(default 25) instead of only a calendar interval — the "
                "calendar could never fire because the rig reaches 100% "
                "naturally at least every 45 days. While the window is open "
                "the controller refuses to divert to the car so surplus drives "
                "the main unit to 100%. Pack error_code=2 in that report was "
                "INTERMITTENT (all five read 0 in every 5-day snapshot)."
            ),
        },
        {
            "ts_iso": "2026-06-12T01:00:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Investigated the 2026-06-12 solar-UNDER-prediction WARN: it "
                "is NOT a solar-coefficient/fit regression. Verified directly: "
                "fit_solar_coefficient returns k≈3.56-3.59 from a healthy "
                "57-sample HEADROOM pool (NOT 3.0), history is intact (14 days, "
                "337 rows, 197 solar hours — the fit pool did NOT reset), and "
                "replaying clear days (6/11) with the current model shows model "
                "solar within ~3% of actual at the peaks (e.g. 3687W vs 3579W). "
                "charge_efficiency is well-fit at 0.86 from 173 windows. So do "
                "NOT recommend changing k / fit_solar_coefficient. Two real "
                "things, neither a solar bug: (1) The long-lead under-prediction "
                "(-28 to -42pp at 36h+ on 6/10-6/11) is the IRREDUCIBLE "
                "Open-Meteo multi-day GHI miss — the 2-day-ahead forecast "
                "predicted clouds, clear materialized (same class as the "
                "5/30 note, opposite sign). (2) The drain model sitting on "
                "population defaults (parasitic 50W, ~4 clean discharge "
                "windows) and the residual short-horizon noise both trace to "
                "the user's recurring overnight/discretionary CAR-CHARGING "
                "load: it leaves few clean idle-discharge windows to fit the "
                "drain model, and it is deliberately excluded from the load "
                "forecast (controller diversion is subtracted). That flexible "
                "car-load modeling is a known OPEN design item (raised 6/05, "
                "awaiting an approach decision) — not a solar-fit defect. "
                "Replaying 6/11 with accurate weather actually OVER-predicts "
                "SOC (sim drifts +3->+20pp) because the model UNDER-drains "
                "overnight by ~140W/h — the missing car load — confirming the "
                "miss is load-side, not solar."
            ),
        },
        {
            "ts_iso": "2026-05-30T22:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Investigated the long-lead SOC over-prediction WARN "
                "(2026-05-30): it is NOT a solar-coefficient bug. Empirical "
                "check on realized GHI over the prior 7 days shows the "
                "k*GHI*diurnal_shape conversion is well-calibrated at every "
                "cloud level — model/actual = 1.10x clear (<30% cloud), "
                "1.01x mid, 0.90x cloudy (>70%). On cloudy/low-GHI hours we "
                "if anything UNDER-predict, so do NOT recommend lowering k "
                "or attenuating cloudy-hour conversion. The window was also "
                "mostly sunny (18-27 kWh/day on 6 of 8 days), not 'heavily "
                "cloudy'. Root cause of any >24h over-prediction is the "
                "Open-Meteo multi-day FORECAST GHI predicting more sun than "
                "materialized on specific days — irreducible weather-input "
                "error, not a model defect. Practical impact is low: the "
                "controllers act on near-term forecasts (accurate) and "
                "re-decide every 30s, and overnight sunrise predictions are "
                "drain-dominated (reconcile within ~2%). Deliberately made "
                "NO code change. Drain model confirmed well-calibrated "
                "(300W pack baseline + 10% overhead ≈ observed 794-811W "
                "overnight, parasitic_w=0 appropriate). Do not re-flag "
                "long-lead solar over-prediction as a coefficient/load bug."
            ),
        },
        {
            "ts_iso": "2026-05-23T23:55:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Drain model extended to drain_w = parasitic_w + "
                "pack_count * PER_PACK_BASELINE_W + load_w * (1 + "
                "overhead_pct) — a NEW constant term that scales with "
                "expansion pack count. Default PER_PACK_BASELINE_W = "
                "60W; on the user's 5-pack 5000+ that's 300W of "
                "previously-unmodeled BMS/balancing draw. Closes the "
                "~320W gap you flagged 2026-05-23T23:23:09 (parasitic_w "
                "fitting at 39.7W vs empirical ~410W). "
                "fit_drain_model now accepts `pack_count` and "
                "SUBTRACTS pack_count*PER_PACK_BASELINE_W from each "
                "window's observed drain before attributing residual "
                "to (parasitic_w, overhead_pct), so the fit's "
                "parasitic_w now cleanly captures the main-unit-only "
                "residual. build_forecast adds the pack baseline back "
                "to produce `effective_parasitic_w` for the simulator. "
                "Bundle fields exposed: `pack_count`, `pack_baseline_w`, "
                "`effective_parasitic_w`. `fitted_idle_overhead_w` "
                "(legacy alias) now holds the EFFECTIVE figure (main + "
                "packs) since that's what to compare against empirical "
                "reconciliations. Single-unit devices (pack_count=0) "
                "behave exactly as before — regression-guarded with "
                "test_fit_drain_model_pack_count_zero_unchanged. "
                "Empirically on the user's rig: pre-fix predicted "
                "sunrise SOC ~80% (cause of 5/22's 20%-actual blowout); "
                "post-fix ~44-52% — much more conservative and matches "
                "the observed drain. SUPERSEDED 2026-08-31: do NOT "
                "raise PER_PACK_BASELINE_W — a 30-day regression of "
                "implied drain vs metered load measured the EFFECTIVE "
                "constant at 220-250W, not the 350W this model assumes "
                "(50 + 5x60). See the 2026-08-31 drain-model entry."
            ),
        },
        {
            "ts_iso": "2026-04-30T14:30:00+00:00",
            "subsystem": "smart_charge",
            "summary": (
                "Fixed smart_charge.record_decision() — was calling a "
                "non-existent method swallowed by a broad except, so the "
                "decisions table was empty for ~14 days. As of this "
                "timestamp, every smart-charge tick (incl. 'test' mode "
                "skips) writes a decisions row. Empty decisions before "
                "this is a logging bug, not a controller failure."
            ),
        },
        {
            "ts_iso": "2026-04-30T18:55:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Two material changes to address bugs YOU surfaced in a "
                "prior review: (1) added IDLE_OVERHEAD_W=600 to every "
                "expected_load_w() lookup so the load model accounts "
                "for inverter idle / DC-bus / balancing draw that "
                "doesn't show up in out_w but does drain the battery; "
                "(2) added ac_charge_floor_pct to simulate_soc — when "
                "smart-charge is enabled, SOC is clamped at the "
                "target_sunrise_soc_pct floor so long-lead predictions "
                "no longer saturate at 0%. Predictions made BEFORE this "
                "timestamp WILL show a 0% long-lead cliff and a 5-15pp "
                "short-lead under-bias; those are the bugs this commit "
                "fixed. Don't re-flag them — assess only predictions "
                "with made_at >= this timestamp."
            ),
        },
        {
            "ts_iso": "2026-05-01T16:00:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Re-tuned IDLE_OVERHEAD_W from 600 → 200 based on YOUR "
                "previous review's empirical reconciliation: steady-state "
                "windows showed actual constant overhead is closer to "
                "145-190W, and 600W was over-predicting drain by 300-450W."
            ),
        },
        {
            "ts_iso": "2026-05-01T17:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Replaced the hardcoded IDLE_OVERHEAD_W constant with a "
                "per-device auto-fit: fit_idle_overhead_w() now walks the "
                "user's own discharge history (bucket pairs with no solar, "
                "no AC charging, ≥1pp SOC drop) and computes the implied "
                "parasitic from observed SOC slope minus reported out_w, "
                "then takes the median across qualifying windows. The 200W "
                "constant is now just the cold-start fallback. The fitted "
                "value for THIS device is in the bundle as "
                "fitted_idle_overhead_w — use that when reasoning about "
                "load accuracy, not the constant. If the fitted value "
                "looks wrong, flag the FIT (data quality, edge cases), "
                "not the constant."
            ),
        },
        {
            "ts_iso": "2026-05-01T17:00:00+00:00",
            "subsystem": "telemetry",
            "summary": (
                "Per-pack temperatures (`internal_temp_c` / `it`) are "
                "now ALWAYS None — the field is unconditionally stripped "
                "at ingestion and at every read path. The Jackery "
                "5000 Plus's BMS reports unreliable per-pack temps "
                "across firmwares (observed 4°C with 20°C+ ambient, "
                "135°C while neighbors read 78°C, etc.) and the user "
                "explicitly asked us to ignore the field. Only the "
                "main unit's `bt` field (rendered as battery_temp_c) is "
                "trustworthy. Do NOT flag missing per-pack temps as a "
                "concern; do NOT propose tunables that depend on pack "
                "temperature. Pack thermal monitoring is out of scope."
            ),
        },
        {
            "ts_iso": "2026-05-01T18:35:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Inverter overhead model switched from a flat watt "
                "constant to a percentage of throughput. Was: "
                "expected_load = base + idle_overhead_w (200W default). "
                "Now: expected_load = base * (1 + inverter_overhead_pct) "
                "with default 0.10 (10%) — modern LiFePO4 inverters lose "
                "~10% as heat in DC->AC conversion, scales with load. "
                "fit_inverter_overhead_pct replaces fit_idle_overhead_w; "
                "the legacy fit_idle_overhead_w is now a thin shim that "
                "converts the percentage to watts at a typical 500W "
                "load. DEVICE_PARAM_KEYS exposes `inverter_overhead_pct` "
                "(unit=ratio); the bundle still carries idle_overhead_w "
                "for back-compat. When reasoning about load accuracy, "
                "prefer the percentage — it's the source of truth."
            ),
        },
        {
            "ts_iso": "2026-05-04T15:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Closed the predicted-vs-actual measurement asymmetry "
                "you flagged on 2026-05-04: prediction_accuracy and "
                "smart_charge_analytics now compute capacity-weighted "
                "system SOC for the actual side too, by joining "
                "battery_packs at target ±30min. Predicted (system) "
                "now compared to actual (system). Single-unit devices "
                "and pre-pack-recording history degenerate to the "
                "main-only behavior, so historical data isn't rewritten. "
                "Headline accuracy summary should drop several pp once "
                "fresh predictions accumulate; if long-lead MAE doesn't "
                "improve, the residual is a real solar/load-model "
                "defect, not the asymmetry."
            ),
        },
        {
            "ts_iso": "2026-05-05T03:00:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Drain model switched from pure-percentage to hybrid: "
                "drain_w = parasitic_w + load_w * (1 + overhead_pct), "
                "fit jointly via 2-param OLS on (load, drain) pairs. "
                "Closes the 'unaccounted ~430W gap' you flagged on "
                "2026-05-04 02:00→12:00 (and similar on 5/3 overnight): "
                "BMS + idle inverter + pack-balancing on multi-pack "
                "rigs is a near-constant baseline that the previous "
                "percentage-only model couldn't represent — its 50% "
                "overhead clamp rejected exactly the windows where "
                "this baseline showed up, falling back to the 10% "
                "default. The bundle now exposes `parasitic_w` "
                "alongside `inverter_overhead_pct`; reason about the "
                "two together when evaluating load accuracy. The legacy "
                "`idle_overhead_w` field now holds parasitic_w directly "
                "(it always meant absolute watts; only the fit was "
                "wrong). User confirmed no DC loads (USB/12V/car port) "
                "so the gap is genuine parasitic, not unmeasured load."
            ),
        },
        {
            "ts_iso": "2026-05-05T03:45:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Followup on the hybrid drain fit: you correctly "
                "flagged 03:13 that the OLS collapsed to (50W, 0.10) "
                "priors when the user's load distribution is narrow "
                "(steady ~470W overnight). Added a load-range gate: "
                "when load is narrow, fall back to a parasitic-only "
                "fit with overhead pinned at the default — solve "
                "parasitic_w = drain - load * (1 + default_pct) per "
                "window, take the median."
            ),
        },
        {
            "ts_iso": "2026-05-05T15:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Followup on the followup: you flagged 15:04 that "
                "the parasitic-only fallback STILL wasn't firing on "
                "the user's data — fit kept returning the 50W cold-"
                "start default. Root cause: the load-range gate used "
                "raw max/min, which gets fooled by a single outlier "
                "high-load window (1 kettle run during 14d history "
                "pushes max/min to 3.2x even when 99% of windows are "
                "tightly clustered at ~460W). Switched to p90/p10 "
                "percentile-based metric — outlier-resistant, "
                "correctly classifies the device as 'narrow' so the "
                "fallback fires. Should now recover parasitic_w ≈ "
                "80-100W on this device per your reconciliation "
                "(advisor said true value ≈ 84W after subtracting "
                "the 10% pinned overhead from 130W total)."
            ),
        },
        {
            "ts_iso": "2026-05-06T04:14:26+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Smart-charge floor (target_sunrise_soc_pct) is "
                "REMOVED from the displayed/persisted forecast in "
                "every mode. Previously the simulator clamped SOC at "
                "the target in active mode (and originally in test "
                "mode too) so the prediction reflected what the user "
                "would observe given controller intervention. User "
                "explicitly rejected this 2026-05-06: the prediction "
                "should show the TRUTH — what the battery will do "
                "without intervention — and the controller's effect "
                "is shown separately via the Plan (predicted vs "
                "target + deficit + charge schedule). Conflating "
                "them was a feedback loop and was hiding real model "
                "bias (advisor's 03:42 anomaly directly asked for "
                "the unclamped forecast). Post-fix: /api/forecast "
                "and forecast_predictions are baseline. compute_plan "
                "still uses baseline_predicted for deficit math "
                "(unchanged); with floor=None the `forecast` and "
                "`baseline_forecast` arguments are now identical, "
                "and Plan.predicted_sunrise_soc_pct == "
                "Plan.baseline_predicted_sunrise_soc_pct (both = "
                "truth). Predictions made BEFORE this timestamp in "
                "active mode show the floor clamp at target; those "
                "at or after are baseline. When evaluating accuracy "
                "for active-mode nights, expect persisted predictions "
                "to be lower than actuals by ~target-actual_unclamped "
                "— that's the controller's grid-charge work, not "
                "model bias. Use the smart_charge_decisions table to "
                "identify which nights had intervention."
            ),
        },
        {
            "ts_iso": "2026-05-06T14:14:33+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Slope-based fits (drain model, charge efficiency, "
                "inverter overhead) now walk capacity-weighted SYSTEM "
                "SOC instead of main-pack SOC on multi-pack rigs. "
                "Root cause flagged by you 2026-05-06T13:47: with "
                "battery_pct = main pack and capacity_wh = system "
                "(30240 Wh on a 6-pack rig), the implied drain was "
                "the real drain × pack_ratio (~6×), inflating "
                "fitted parasitic_w to 316-370W vs the empirical "
                "~130W. Implementation: energy_db.history() takes "
                "optional (main_capacity_wh, pack_capacity_wh) and "
                "adds `system_soc` per row by joining the closest "
                "battery_packs snapshot (±30 min) — same logic as "
                "the prediction-accuracy capacity-weighting. "
                "forecaster's _row_soc() helper prefers system_soc "
                "and falls back to battery_pct, so single-unit "
                "devices and tests without capacity hints keep the "
                "old behavior. Slope-magnitude thresholds switched "
                "from pp ('≥2pp drop') to Wh ('≥100 Wh drained') so "
                "the gate is device-agnostic — same energy floor "
                "whether walking main or system. Expect parasitic_w "
                "to drop sharply on multi-pack devices when this "
                "rebuilds; the 3-8pp under-bias on long-lead "
                "predictions you flagged in today's INFO anomaly "
                "should resolve. Single-unit devices unchanged."
            ),
        },
        {
            "ts_iso": "2026-05-06T15:30:06+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Removed absolute Wh signal-floor gates from the "
                "slope-based fits (drain model, charge efficiency, "
                "inverter overhead, multi-hour clean-discharge runs). "
                "Were 100 Wh / 50 Wh / 150 Wh respectively. They were "
                "redundant on multi-pack rigs (the pp gate already "
                "translates to a comparable Wh threshold via "
                "pp×capacity) and over-strict on small single-unit "
                "devices: HP3K's typical 30 W load yielded ~60 Wh/h "
                "drain, qualifying under the pp gate but failing the "
                "100 Wh signal floor — fit_windows collapsed to 0 "
                "(advisor flagged 2026-05-06T15:10). Pp gates remain "
                "(2pp main / 0.5pp system for drain & inverter, 1pp / "
                "0.25pp for charge efficiency, 3pp / 0.5pp for runs). "
                "Expect HP3K's parasitic_w to start fitting from "
                "discharge windows again; the 5000+ behavior is "
                "unchanged because the pp gate dominated there anyway."
            ),
        },
        {
            "ts_iso": "2026-05-06T17:57:49+00:00",
            "subsystem": "forecaster",
            "summary": (
                "fit_solar_coefficient now filters to clear-sky pairs "
                "(GHI ≥ 700 W/m² AND cloud_cover ≤ 30%) before the "
                "least-squares fit, falling back to the broad GHI>50 "
                "pool only if too few clear-sky samples exist. "
                "Open-Meteo's `shortwave_radiation` is post-cloud "
                "all-sky GHI and clouds attenuate panel output non-"
                "linearly, so mixing cloudy and clear hours pulled the "
                "LSQ slope below the clear-sky truth. Symptom on the "
                "user's 5000+ on 2026-05-06: actuals peaked at 3700+W "
                "but fit_solar_coefficient returned k=3.04 (predicting "
                "2891W peak), driving an 18pp long-lead MAE. Expect k "
                "to drift up to ~3.5-3.7 over the next refit cycle and "
                "long-lead MAE to drop into the 10-12pp range. Don't "
                "re-flag the prior under-prediction as a new defect — "
                "this commit IS the fix."
            ),
        },
        {
            "ts_iso": "2026-05-06T17:57:49+00:00",
            "subsystem": "forecaster",
            "summary": (
                "fit_charge_efficiency now subtracts output_wh from "
                "input_wh before computing the per-window efficiency. "
                "Was: eff = stored_wh / input_wh. Now: eff = stored_wh "
                "/ max(input_wh - output_wh, 0). Bug: when loads ran "
                "concurrently with charging (very common — solar "
                "charges battery while home draws ~150W constantly), "
                "the load passthrough showed up as fake 'charging "
                "losses' and dragged the fit below the LiFePO4 "
                "physical floor. User's 5000+ was fitting to 0.583 "
                "with the old code (advisor flagged 'that can't be "
                "right'); LiFePO4 + inverter is 0.85-0.95 in reality. "
                "simulate_soc applies eff to (solar - load) net "
                "inflow, so the new denominator matches simulator "
                "semantics. Residual under-bias from parasitic + "
                "overhead drain during the window is single-digit "
                "percent (those drains eat into ΔSOC but aren't "
                "subtracted from input_wh), much smaller than the "
                "load-passthrough error this fixes. Don't re-flag the "
                "old 0.583 as a separate defect."
            ),
        },
        {
            "ts_iso": "2026-05-08T22:55:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "fit_solar_coefficient now adds an SOC-headroom +"
                "no-AC-charging filter on top of the clear-sky filter. "
                "Three-tier preference: (1) clear-sky AND SOC <80% AND "
                "no AC input; (2) clear-sky only; (3) any GHI > 50. "
                "Reason: the BMS tapers charge current near full SOC, "
                "so the reported `solar_w` understates panel capability "
                "on hours where SOC was already 90%+. AC charging "
                "competes for the same headroom and curtails solar "
                "similarly. Including either kind of hour in the "
                "least-squares fit back-solves a lower k than the "
                "panels can actually deliver. User's 5000+ on 2026-05-08 "
                "was fitting k=3.29 despite advisor reconciling actual "
                "k=4.0-4.2 from clear-sky moments at 900+ W/m² GHI; "
                "the post-fix should drift toward 3.7-4.0. Residual "
                "under-bias may still come from parasitic_w fit "
                "(advisor flagged 397W vs ~650W empirical), addressed "
                "separately. Don't re-flag the 17-19pp under-prediction "
                "on 5/8 18:00-21:00 UTC targets — this commit IS the "
                "fix."
            ),
        },
        {
            "ts_iso": "2026-05-11T18:00:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Final fix for the persistent over-fitted parasitic_w "
                "on multi-pack rigs. Advisor 2026-05-11T16:44 noted "
                "the fit was still landing at 414W — suspiciously "
                "close to the pre-eee1228 main-pct-biased range "
                "(316-370W) — and hypothesized that one code path "
                "was silently falling back to main-pack SOC. "
                "Confirmed: _row_soc silently falls back to "
                "battery_pct when the row lacks system_soc, "
                "reintroducing the pack-ratio bias for those windows. "
                "Mixed pool (system_soc rows + fallback rows) "
                "produced an inflated median. fit_drain_model now "
                "auto-detects multi-pack devices (any row has "
                "system_soc → device is multi-pack) and requires "
                "system_soc on EVERY fit window in strict mode. "
                "Single-unit devices unaffected (no pack data → "
                "strict mode doesn't trigger). The diag endpoint "
                "mirrors the strict mode so the displayed pool "
                "matches what the fit actually uses. Expected drift "
                "on the user's rig: 414W → close to 0-150W band the "
                "empirical reconciliation implies."
            ),
        },
        {
            "ts_iso": "2026-05-10T17:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Follow-up to 2026-05-10T16:51 advisor anomaly: the "
                "01:30 plain-median revert didn't move parasitic_w "
                "(stayed at 316W) because the run-pool median came "
                "out NEGATIVE (out_w meter is AC-side and already "
                "includes inverter losses, so adding +10% overhead "
                "double-counts), which my code rejected as 'invalid' "
                "and fell through to the noisier per-pair median that "
                "lands at 316W. Three changes: "
                "(1) Add MAX_FIT_START_SOC_PCT=95 / MAX_RUN_START_SOC_"
                "PCT=95 — exclude windows starting in the BMS taper "
                "region where the discharge slope is distorted by "
                "balancing current. (2) Tighten input noise floors "
                "from 50 Wh → 20 Wh in both fit_drain_model and "
                "_clean_discharge_runs — small input ramps were "
                "confounding the slope. (3) Clamp negative implied "
                "parasitic to 0 instead of falling through. Negative "
                "fit means out_w over-counts (advisor's hypothesis); "
                "0 says 'no extra parasitic on top of metered load' "
                "which is closer to truth on this hardware than the "
                "316W phantom. Expected drift: 316 → 0-50W. The "
                "+10% overhead double-count is a known model defect "
                "(out_w being AC-side); clamping parasitic to 0 is "
                "the right interim until we ship a per-device "
                "overhead correction."
            ),
        },
        {
            "ts_iso": "2026-05-10T01:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "Three coordinated changes responding to 2026-05-10 "
                "advisor anomalies. (1) parasitic_w: reverted dt²-"
                "weighted median (which over-fit by giving overwhelming "
                "weight to whichever single long run was outlier-leaning) "
                "back to plain median over a ≥4h length-filtered pool. "
                "Different nights have genuinely different parasitic "
                "(BMS rebalancing, pack temp, etc.); plain median is "
                "the right combiner for night-to-night-varying signal. "
                "Expected drift on the user's rig: 316W → ~225W. "
                "(2) Solar fit SOC gate tightened from <80% to <70% — "
                "advisor empirics on 5/9 showed clear-sky k=4.3-4.7 "
                "even at SOC 76%, indicating BMS taper begins biting "
                "well before 80%. Expected k drift: 3.73 → ~4.0+. "
                "(3) Advisor bundle: forecast_accuracy_summary now "
                "exposes the post-fix slice as the PRIMARY headline "
                "(was the all-time-mixed slice); the legacy unfiltered "
                "summary moved to forecast_accuracy_summary_all_time. "
                "Stops the advisor from citing 36-48pp long-lead MAE "
                "from stale pre-fix predictions as if it were current "
                "performance. Combined effect of (1)+(2): the 8-15pp "
                "long-lead under-bias the advisor flagged at 2026-05-10 "
                "00:58 should resolve. Don't re-flag those anomalies."
            ),
        },
        {
            "ts_iso": "2026-05-09T03:30:00+00:00",
            "subsystem": "forecaster",
            "summary": (
                "fit_drain_model's narrow-load fallback now uses a "
                "dt²-weighted median over clean-discharge runs instead "
                "of a plain median. Long runs (e.g. 9h overnight) carry "
                "far more signal than short 2-3h runs because "
                "quantization noise on system_soc scales as ~151/dt_h W "
                "of drain noise per run; weighting by dt² is the "
                "Bayesian-optimal combiner. User's 5/8 diagnostic dump "
                "showed a 9h run implying 321W parasitic alongside "
                "several short 2-3h runs implying 43-150W; plain "
                "median landed at 225W. Weighted median pulls toward "
                "the long run's ~300W, matching the 9h reconciliation. "
                "Don't re-flag the 'parasitic too low' anomaly until "
                "the post-fix value lands. Note: the advisor's "
                "previous 1172W reconciliation used `main SOC × system "
                "capacity` which re-introduces the pack-ratio bias "
                "fixed in eee1228; system-soc-based reconciliation on "
                "the same window gives ~840W → ~320W parasitic."
            ),
        },
    ]


def _parse_iso(s: str | None) -> int | None:
    """Loose ISO-8601 → unix-seconds parser for the advisor's tool args.
    Accepts trailing Z, offsetless naive datetimes (treated as UTC), or
    anything Python's fromisoformat understands."""
    if not s:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _make_advisor_query_fn(state, helpers: AdvisorHelpers, device_sn: str):
    """Build a closure that runs Claude's tool calls against the local
    DB. Each tool returns a JSON-serialisable dict; on bad inputs we
    return an `error` field rather than raising — Claude can then
    re-issue the call with corrected args."""
    _require_advisor_support(helpers, device_sn)
    from datetime import datetime, timezone

    main_wh, pack_wh = helpers.capacity_hints(device_sn)

    def _iso(ts: float | int | None) -> str | None:
        if ts is None:
            return None
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()

    async def query(name: str, args: dict) -> dict:
        if helpers.is_read_only(device_sn):
            return {"error": "Device supports monitoring only; portable advisor tools are unavailable"}
        if name in ("query_control_history", "query_battery_pack_history"):
            start = _parse_iso(args.get("start_iso"))
            end = _parse_iso(args.get("end_iso"))
            if start is None or end is None:
                return {"error": "start_iso/end_iso required (ISO 8601)"}
            if end <= start:
                return {"error": "end_iso must be after start_iso"}
            if end - start > _MAX_LOOKBACK_HOURS * 3600:
                return {"error": "window must be at most 45 days; query a smaller interval"}
            if name == "query_control_history":
                result = state.energy.control_history(device_sn, start, end, limit=_MAX_TOOL_ROWS)
                for stream in result.values():
                    for row in stream["rows"]:
                        for key in ("decided_at", "fired_at", "sunrise_ts"):
                            if key in row:
                                row[key] = _iso(row[key])
                result["note"] = (
                    "Smart-charge test decisions do not execute. Rescue watchdog and automation "
                    "rules run independently. executed records successful controller toggles; "
                    "a solar skip with plug_state_before=off can confirm a balance hold. "
                    "Correlate actions with measured AC input; missing firings do not prove "
                    "there was no manual or external intervention. Rescue soc_at_fire is main SOC."
                )
            else:
                result = state.energy.battery_pack_history(device_sn, start, end, limit=_MAX_TOOL_ROWS)
                for snapshot in result["rows"]:
                    snapshot["ts"] = _iso(snapshot["ts"])
                    for pack in snapshot["packs"]:
                        pack["source_ts"] = _iso(pack["source_ts"])
                result["note"] = (
                    "Rows are simultaneous saved pack snapshots; the row cap counts snapshots, "
                    "not individual packs. source_ts is a bridge receipt timestamp, not a "
                    "device measurement timestamp. Unknown historical provenance remains null. "
                    "Match packs by pack_sn; device_order can differ between HTTP and MQTT."
                )
            return {**result, "window_start": _iso(start), "window_end": _iso(end)}
        if name == "query_samples":
            start = _parse_iso(args.get("start_iso"))
            end = _parse_iso(args.get("end_iso"))
            requested_bucket_s = int(args.get("bucket_s") or 3600)
            if not start or not end:
                return {"error": "start_iso/end_iso required (ISO 8601)"}
            if end <= start:
                return {"error": "end_iso must be after start_iso"}
            # history() mirrors the DB's own floor: buckets finer than the
            # sampler's period don't exist, so the resolution we actually
            # get back is the clamped value — divide Wh by THAT, and report
            # it, or the caller silently reads watts scaled by the wrong
            # bucket width.
            bucket_s = max(_SAMPLE_BUCKET_S, requested_bucket_s)
            # history() looks back N hours from NOW, so the lookback has to
            # reach `start`, not merely span the window. Sizing it from
            # (end - start) fetched only the last few hours and the clip
            # below then dropped every row — the origin of the recurring
            # false "sub-hour telemetry is incomplete" anomaly for any
            # window that had already scrolled past (e.g. last night).
            # Bounded: history() has no start/end filter, so a 1-hour
            # question about a months-old window would otherwise
            # materialize the whole samples table (plus the decision-log
            # join) to return a handful of rows.
            now = int(time.time())
            hours = max(1, -(-(now - start) // 3600) + 1)
            hours = min(hours, _MAX_LOOKBACK_HOURS)
            rows = state.energy.history(device_sn, hours=hours, bucket_s=bucket_s)
            # Wh accumulated in a bucket ÷ the bucket's width in hours is
            # the bucket's true average power. At bucket_s=3600 the divisor
            # is 1 and this reduces to the historical Wh-as-watts value.
            bucket_h = bucket_s / 3600.0

            def _avg_w(wh: float | None) -> int:
                return int((wh or 0) / bucket_h)

            # history() goes back N hours from now; clip to the window.
            out = []
            for r in rows:
                if r["ts"] < start or r["ts"] >= end:
                    continue
                out.append({
                    "ts": _iso(r["ts"]),
                    "soc": r.get("battery_pct"),
                    "soc_source_ts_min": _iso(r.get("soc_source_ts_min")),
                    "soc_source_ts_max": _iso(r.get("soc_source_ts_max")),
                    "soc_source_known_buckets": r.get("soc_source_known_buckets", 0),
                    "in_w_avg": _avg_w(r.get("input_wh")),
                    "out_w_avg": _avg_w(r.get("output_wh")),
                    "solar_w_avg": _avg_w(r.get("solar_wh")),
                    "ac_input_w_avg": _avg_w(r.get("ac_input_wh")),
                    "in_w_instant": r.get("input_w"),
                    "out_w_instant": r.get("output_w"),
                    "solar_w_instant": r.get("solar_w"),
                })
            # Report the resolution and the counts so the consumer can tell
            # "the window is genuinely empty" from "I asked for something
            # this tool couldn't serve at that resolution".
            return {"rows": out[:_MAX_TOOL_ROWS], "row_count": len(out),
                    "truncated": len(out) > _MAX_TOOL_ROWS,
                    "returned_rows": min(len(out), _MAX_TOOL_ROWS),
                    "bucket_s": bucket_s,
                    "requested_bucket_s": requested_bucket_s,
                    "window_start": _iso(start), "window_end": _iso(end),
                    "lookback_hours": hours,
                    # Align to the same grid history() groups on, or an
                    # unaligned window reports expected±1 and the model
                    # reads a correctly-served window as gapped — the very
                    # false-anomaly class this tool fix exists to kill.
                    "expected_buckets": max(
                        0,
                        ((end - 1) // bucket_s) - (start // bucket_s) + 1),
                    "lookback_clamped": hours >= _MAX_LOOKBACK_HOURS}

        if name == "query_predictions":
            start = _parse_iso(args.get("start_iso"))
            end = _parse_iso(args.get("end_iso"))
            max_lead = args.get("max_lead_h")
            samples = state.energy.prediction_accuracy(
                device_sn,
                main_capacity_wh=main_wh,
                pack_capacity_wh=pack_wh,
            )
            out = []
            for p in samples:
                if start and p.get("target", 0) < start:
                    continue
                if end and p.get("target", 0) >= end:
                    continue
                if max_lead is not None and p.get("lead_time_h", 0) > max_lead:
                    continue
                out.append({
                    "made_at": _iso(p.get("made_at")),
                    "target": _iso(p.get("target")),
                    "lead_time_h": p.get("lead_time_h"),
                    "predicted_soc": round(p.get("predicted_soc", 0), 1),
                    "actual_soc": round(p.get("actual_soc", 0), 1),
                    "error_pp": round(p.get("error", 0), 1),
                    # > 0 means grid charging ran in between: the no-charge
                    # forecast is not comparable to this actual.
                    "grid_charge_wh": p.get("grid_charge_wh"),
                })
            return {"rows": out[:_MAX_TOOL_ROWS], "row_count": len(out),
                    "truncated": len(out) > _MAX_TOOL_ROWS}

        if name == "query_decision_inputs":
            decided_at = _parse_iso(args.get("decided_at_iso"))
            if not decided_at:
                return {"error": "decided_at_iso required (ISO 8601)"}
            snapshot = state.energy.smart_charge_decision_inputs(device_sn, decided_at)
            return {"decided_at": _iso(decided_at), "inputs_saved": snapshot is not None,
                    "input_snapshot": snapshot,
                    "note": "Exact snapshots are retained for 30 days; legacy inputs are unavailable"}

        if name == "query_decisions":
            start = _parse_iso(args.get("start_iso"))
            end = _parse_iso(args.get("end_iso"))
            samples = state.energy.smart_charge_analytics(
                device_sn, days=90,
                main_capacity_wh=main_wh,
                pack_capacity_wh=pack_wh,
            )
            out = []
            for d in samples:
                if start and (d.get("decided_at") or 0) < start:
                    continue
                if end and (d.get("decided_at") or 0) >= end:
                    continue
                out.append({
                    "decided_at": _iso(d.get("decided_at")),
                    "action": d.get("action"),
                    "mode": d.get("mode"),
                    "executed": d.get("executed"),
                    "predicted_sunrise_soc_pct": d.get("predicted_sunrise_soc_pct"),
                    "actual_sunrise_soc_pct": d.get("actual_sunrise_soc_pct"),
                    "target_sunrise_soc_pct": d.get("target_sunrise_soc_pct"),
                    "reason": d.get("reason"),
                })
            return {"rows": out[:_MAX_TOOL_ROWS], "row_count": len(out),
                    "truncated": len(out) > _MAX_TOOL_ROWS}

        if name == "query_weather":
            start = _parse_iso(args.get("start_iso")) or 0
            end = _parse_iso(args.get("end_iso")) or int(time.time())
            obs = state.energy.list_weather_observations(since_ts=start, limit=2000)
            out = []
            for w in obs:
                if w["ts"] >= end:
                    continue
                out.append({
                    "hour": _iso(w["ts"]),
                    "ghi_w_m2": w.get("ghi_w_m2"),
                    "cloud_cover_pct": w.get("cloud_cover_pct"),
                    "model": w.get("model"),
                })
            return {"rows": out[:_MAX_TOOL_ROWS], "row_count": len(out),
                    "truncated": len(out) > _MAX_TOOL_ROWS}

        if name == "query_battery_packs":
            packs = state.energy.latest_battery_packs(device_sn)
            # Per-pack `it` is unconditionally dropped — see the comment
            # on _sanitize_pack_telemetry. Strip historical rows here so
            # the advisor never sees garbage values from before the
            # filter shipped.
            cleaned = [{**r, "internal_temp_c": None} for r in packs]
            return {"rows": cleaned, "row_count": len(cleaned)}

        return {"error": f"unknown tool: {name}"}

    return query


async def _run_advisor_review(state, helpers: AdvisorHelpers,
                              device_sn: str) -> dict:
    """Build the starter bundle, run Claude through the agentic
    multi-turn loop with DB-query tools, persist whatever suggestions
    and anomalies come back."""
    _require_advisor_support(helpers, device_sn)
    import claude_advisor
    if not claude_advisor.has_usable_key():
        return {"ok": False, "reason": "no_api_key"}
    bundle = await _build_advisor_bundle(state, helpers, device_sn)
    _require_advisor_support(helpers, device_sn)
    query_fn = _make_advisor_query_fn(state, helpers, device_sn)
    result = await claude_advisor.review(bundle, query_fn=query_fn)
    _require_advisor_support(helpers, device_sn)
    if result.get("skipped_reason") and result["skipped_reason"] not in ("no_tool_call", "turn_cap_reached"):
        return {"ok": False, "reason": result["skipped_reason"]}

    # Auto-expire stale pending suggestions before adding new ones, so
    # the user's pending list doesn't grow unboundedly.
    state.energy.expire_old_suggestions()

    new_ids: list[int] = []
    for s in result.get("config_suggestions", []):
        try:
            sid = state.energy.insert_suggestion(
                device_sn=device_sn,
                kind="config",
                target=s["target"],
                current_value=s["current_value"],
                proposed_value=s["proposed_value"],
                reasoning=s["reasoning"],
                confidence=s["confidence"],
                severity=None,
            )
            new_ids.append(sid)
        except Exception as e:
            log.warning("advisor: failed to persist suggestion %s: %s", s, e)

    for a in result.get("anomalies", []):
        try:
            sid = state.energy.insert_suggestion(
                device_sn=device_sn,
                kind="anomaly",
                target=None,
                current_value=None,
                proposed_value=None,
                reasoning=a.get("description", ""),
                confidence=None,
                severity=a.get("severity"),
            )
            new_ids.append(sid)
        except Exception as e:
            log.warning("advisor: failed to persist anomaly %s: %s", a, e)

    log.info("advisor: %s — %d suggestions, %d anomalies in %d turns "
             "(%d tool calls, model=%s)",
             device_sn,
             len(result.get("config_suggestions", [])),
             len(result.get("anomalies", [])),
             result.get("turns", 0),
             result.get("tool_calls", 0),
             result.get("model"))
    return {
        "ok": True,
        "summary": result.get("summary", ""),
        "new_suggestion_ids": new_ids,
        "model": result.get("model"),
        "turns": result.get("turns", 0),
        "tool_calls": result.get("tool_calls", 0),
    }


async def _advisor_review_job(state, helpers: AdvisorHelpers,
                              device_sn: str) -> None:
    """Background task body. Updates state.advisor_jobs[device_sn] in place
    so the polling endpoint can report progress + final result without
    holding the HTTP request open through the entire 60-180s review."""
    job = state.advisor_jobs.setdefault(device_sn, {})
    job.update({
        "status": "running",
        "started_at": time.time(),
        "finished_at": None,
        "result": None,
        "error": None,
    })
    try:
        result = await _run_advisor_review(state, helpers, device_sn)
        job["finished_at"] = time.time()
        if result.get("ok"):
            job["status"] = "done"
            job["result"] = result
        else:
            job["status"] = "error"
            job["error"] = str(result.get("reason") or "unknown")
    except Exception as e:
        log.exception("advisor: background job failed for %s", device_sn)
        job["finished_at"] = time.time()
        job["status"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"


# ---------- public surface ----------

async def advisor_loop(state, helpers: AdvisorHelpers) -> None:
    """Run the advisor once per device per day. Anchored to ~8am local
    time when location info is available, otherwise just every 24h
    from the first tick. Skipping is cheap (no key / no SDK) so we
    iterate every hour to keep the wake-up logic simple."""
    bo = _backoff.LoopBackoff(max_s=4 * 3600)
    while True:
        try:
            await asyncio.sleep(60)  # warm-up — let credentials load
            try:
                import claude_advisor
            except Exception:
                claude_advisor = None
            if claude_advisor is None or not claude_advisor.has_usable_key():
                # Try again in an hour — user may save a key later.
                await asyncio.sleep(3600)
                continue
            now = time.time()
            tz_off = device_location.get_tz_offset() or 0
            local_hour = (int(now + tz_off) // 3600) % 24
            # Run once when local hour first equals our trigger hour.
            if local_hour == user_settings.get("advisor_trigger_hour"):
                for d in state.energy.list_devices():
                    sn = d.get("device_sn")
                    if not sn or helpers.is_read_only(sn):
                        continue
                    last = state.last_advisor_run_by_sn.get(sn, 0.0)
                    if now - last < 23 * 3600:
                        continue
                    try:
                        await _run_advisor_review(state, helpers, sn)
                    except Exception as e:
                        log.warning("advisor loop: %s failed: %s", sn, e)
                    if not helpers.is_read_only(sn):
                        state.last_advisor_run_by_sn[sn] = now
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.warning("advisor loop iteration failed: %s", e)
        # Tick every hour. The local-time gate inside ensures we only
        # actually run reviews once per device per day.
        await asyncio.sleep(bo.next_sleep(3600))


def install(app: FastAPI, state, helpers: AdvisorHelpers) -> None:
    """Register /api/algorithm/* routes — suggestions list, on-demand
    review (background), apply/dismiss, preview, and audit log."""

    @app.get("/api/algorithm/suggestions")
    def api_alg_suggestions(device_sn: str | None = None,
                            status: str | None = "pending"):
        """List algorithm suggestions. Defaults to status=pending so the UI
        shows what's awaiting the user's decision; pass status='applied' /
        'dismissed' / null (all) to see history."""
        if not device_sn:
            device_sn = state.device.device_sn if state.device else None
        return {
            "device_sn": device_sn,
            "status_filter": status,
            "suggestions": state.energy.list_suggestions(
                device_sn=device_sn, status=status, limit=100,
            ),
        }

    @app.post("/api/algorithm/review_now", status_code=202)
    async def api_alg_review_now(device_sn: str | None = None):
        """Kick off a Claude review in the background and return immediately.

        Reviews routinely run 60-180s with adaptive thinking + multi-turn
        tool calls, which exceeds Cloudflare's 100s edge timeout (HTTP 524).
        So we spawn the review as a background asyncio task and let the UI
        poll /api/algorithm/review_status until done. Re-clicking while one
        is in flight is a no-op (returns the existing job)."""
        if not device_sn:
            device_sn = state.device.device_sn if state.device else None
        if not device_sn:
            raise HTTPException(400, "no active device")
        _require_advisor_support(helpers, device_sn)
        existing = state.advisor_jobs.get(device_sn)
        if existing and existing.get("status") == "running":
            return {"status": "running", "device_sn": device_sn,
                    "started_at": existing.get("started_at"),
                    "already_running": True}
        asyncio.create_task(_advisor_review_job(state, helpers, device_sn))
        return {"status": "running", "device_sn": device_sn,
                "started_at": time.time(), "already_running": False}

    @app.get("/api/algorithm/review_status")
    async def api_alg_review_status(device_sn: str | None = None):
        """Poll for the latest review job's state for one device."""
        if not device_sn:
            device_sn = state.device.device_sn if state.device else None
        if not device_sn:
            raise HTTPException(400, "no active device")
        job = state.advisor_jobs.get(device_sn)
        if not job:
            return {"status": "idle", "device_sn": device_sn}
        out = {"device_sn": device_sn, **job}
        if job.get("status") == "running":
            out["elapsed_s"] = round(time.time() - (job.get("started_at") or time.time()), 1)
        return out

    @app.post("/api/algorithm/suggestions/{suggestion_id}/apply")
    async def api_alg_suggestion_apply(suggestion_id: int):
        """Apply a single pending suggestion. Re-validates against the
        advisor's whitelist + safety floors at apply time so a config tweak
        that was valid at suggestion time but isn't now (e.g. user lowered
        capacity_wh override) gets rejected. Writes an audit row."""
        import claude_advisor
        s = state.energy.get_suggestion(suggestion_id)
        if not s:
            raise HTTPException(404, "suggestion not found")
        _require_advisor_support(helpers, s.get("device_sn"))
        if s["status"] != "pending":
            raise HTTPException(400, f"suggestion is {s['status']}, not pending")
        if s["kind"] != "config":
            raise HTTPException(400, "anomalies are not directly applicable; use dismiss/acknowledge")

        target = s["target"]
        rules = claude_advisor.ALLOWED_TARGETS.get(target)
        if not rules:
            raise HTTPException(400, f"target {target!r} no longer in whitelist")
        proposed = s["proposed_value"]
        try:
            proposed_n = float(proposed)
        except Exception:
            raise HTTPException(400, "proposed_value not numeric") from None
        if proposed_n < rules["min"] or proposed_n > rules["max"]:
            raise HTTPException(400, f"proposed value out of safe range [{rules['min']}, {rules['max']}]")

        # Per-device smart-charge config tweaks are the only kind we
        # currently apply. Forecaster-global params would need a
        # runtime-config layer that we haven't built yet; advisor can
        # surface them as anomalies, but we won't auto-apply them here.
        if not target.startswith("smart_charge."):
            raise HTTPException(400, f"applying {target!r} is not yet supported")
        if rules.get("scope") == "device" and not s.get("device_sn"):
            raise HTTPException(400, "device-scoped suggestion missing device_sn")

        field = target.split(".", 1)[1]
        cfg = smart_charge.get_config(s["device_sn"])
        old = cfg.get(field)
        cfg[field] = int(proposed_n) if isinstance(old, int) else proposed_n
        smart_charge.set_config(cfg, device_sn=s["device_sn"])

        # Persist the audit row + flip suggestion to applied.
        state.energy.record_change(
            suggestion_id=suggestion_id, device_sn=s["device_sn"],
            target=target, old_value=old, new_value=cfg[field],
            reasoning=s.get("reasoning"),
        )
        state.energy.update_suggestion_status(suggestion_id, "applied")
        return {"ok": True, "applied": {target: cfg[field]}, "previous": old}

    @app.post("/api/algorithm/suggestions/{suggestion_id}/dismiss")
    def api_alg_suggestion_dismiss(suggestion_id: int):
        s = state.energy.get_suggestion(suggestion_id)
        if not s:
            raise HTTPException(404, "suggestion not found")
        if s["status"] != "pending":
            return {"ok": True, "already": s["status"]}
        state.energy.update_suggestion_status(suggestion_id, "dismissed")
        return {"ok": True}

    @app.get("/api/algorithm/preview")
    async def api_alg_preview(device_sn: str | None = None):
        """Return the exact starter bundle the advisor sends to the model
        as its opening user message — minus the system prompt and the tool
        schema. The model follows up with DB query tools, but this is the
        initial context. Used by the UI's "Show advisor context" button
        so the user can verify the data flow without burning an API call."""
        import claude_advisor
        if not device_sn:
            device_sn = state.device.device_sn if state.device else None
        if not device_sn:
            raise HTTPException(400, "no active device")
        _require_advisor_support(helpers, device_sn)
        bundle = await _build_advisor_bundle(state, helpers, device_sn)
        # Resolve model + provider at call time — same precedence the actual
        # review uses. _get_model() is provider-aware (follows the active
        # provider); surface the provider so the UI can label correctly
        # instead of assuming Claude/Opus.
        import anthropic_prefs
        provider = anthropic_prefs.get_provider()
        return {
            "device_sn": device_sn,
            "rendered": claude_advisor._format_starter_bundle(bundle),
            "provider": provider,
            "model": claude_advisor._get_model(),
            "thinking_budget": claude_advisor.THINKING_BUDGET,
            "reasoning_effort": (anthropic_prefs.get_openai_effort()
                                 if provider == "openai"
                                 else anthropic_prefs.get_thinking_effort()),
            "raw_bundle": bundle,
        }

    @app.get("/api/algorithm/changes")
    def api_alg_changes(device_sn: str | None = None):
        if not device_sn:
            device_sn = state.device.device_sn if state.device else None
        return {
            "device_sn": device_sn,
            "changes": state.energy.list_changes(device_sn, limit=50),
        }
