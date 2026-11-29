"""Bounded same-day solar correction from completed observations."""
from __future__ import annotations

import math
from typing import Any


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def fit_intraday_solar_scale(
    history: list[dict[str, Any]],
    weather: list[dict[str, Any]],
    coefficient: float,
    diurnal_shape: dict[int, float],
    *,
    now_ts: float,
    utc_offset_seconds: int = 0,
) -> dict[str, Any]:
    """Correct only today's remaining solar, never tomorrow's weather.

    Require two complete daylight hours with fresh SOC receipts, headroom,
    no AC competition and consistently biased observed/model energy. Apply
    half the energy-weighted bias, bounded to +/-20% for ordinary misses.
    Two consecutive severe shortfalls instead use measured yield plus a
    0.1 ratio allowance, with a 0.2 floor. This temporary site-yield correction
    never changes the global coefficient. No cloud attenuation is added.
    """
    result = {"scale": 1.0, "source": "base_model", "eligible_hours": 0,
              "reason": "insufficient_qualified_hours"}
    if not _finite(now_ts) or not _finite(coefficient) or coefficient <= 0:
        return result
    day = int((now_ts + utc_offset_seconds) // 86400)
    by_end = {int(w['ts']): w for w in weather
              if _finite(w.get('ts')) and w['ts'] <= now_ts}
    pairs: list[tuple[float, float, int]] = []
    seen: set[int] = set()
    for row in history:
        ts = row.get('ts')
        if not _finite(ts) or ts % 3600 or ts + 3600 > now_ts:
            continue
        stamp = int(ts)
        if (stamp + utc_offset_seconds) // 86400 != day:
            continue
        if stamp in seen:
            return {**result, "reason": "duplicate_history"}
        seen.add(stamp)
        if row.get('history_complete') is not True or row.get('soc_fit_excluded'):
            continue
        known = row.get('soc_source_known_buckets')
        first = row.get('soc_source_ts_min')
        last = row.get('soc_source_ts_max')
        if (not all(_finite(v) for v in (known, first, last)) or known < 60
                or first < ts - 120 or last > ts + 3600):
            continue
        soc = row.get('system_soc', row.get('battery_pct'))
        main_soc = row.get('battery_pct')
        ac = row.get('ac_input_w')
        measured = row.get('solar_wh')
        if not all(_finite(v) for v in (soc, main_soc, ac, measured)):
            continue
        if not (0 <= soc <= 70 and 0 <= main_soc <= 70 and 0 <= ac <= 50 and measured >= 0):
            continue
        conditions = by_end.get(stamp + 3600)
        # The blended direct/diffuse irradiance when the split model is in use.
        ghi = conditions.get('solar_irradiance_w_m2', conditions.get('ghi_w_m2')) if conditions else None
        hour = ((stamp + utc_offset_seconds) % 86400) // 3600
        shape = diurnal_shape.get(hour, 1.0)
        if not _finite(ghi) or ghi < 100 or not _finite(shape) or shape <= 0:
            continue
        predicted = coefficient * ghi * shape
        if predicted < 100 or not 0 <= measured / predicted <= 2:
            continue
        pairs.append((measured, predicted, stamp + 3600))
    # Recent independent hours describe current conditions; old clouds/shade
    # must not suppress a recovery later in the day, or hide a new shortfall.
    pairs = sorted(pairs, key=lambda pair: pair[2])[-2:]
    result['eligible_hours'] = len(pairs)
    if len(pairs) < 2:
        return result
    if now_ts - max(p[2] for p in pairs) > 2 * 3600:
        return {**result, 'reason': 'stale_observations'}
    if pairs[1][2] - pairs[0][2] != 3600:
        return {**result, 'reason': 'nonconsecutive_observations'}
    ratios = [actual / predicted for actual, predicted, _ in pairs]
    if max(ratios) - min(ratios) > 0.4:
        return {**result, 'reason': 'inconsistent_observations'}
    if not (min(ratios) >= 1.08 or max(ratios) <= 0.92):
        return {**result, 'reason': 'no_consistent_material_bias'}
    ratio = sum(p[0] for p in pairs) / sum(p[1] for p in pairs)
    if max(ratios) < 0.6:
        return {**result, 'scale': round(max(0.2, ratio + 0.1), 6),
                'source': 'intraday_observations', 'reason': 'severe_site_shortfall',
                'observed_ratio': round(ratio, 6)}
    scale = max(0.8, min(1.2, 1 + 0.5 * (ratio - 1)))
    return {**result, 'scale': round(scale, 6), 'source': 'intraday_observations',
            'reason': 'consistent_same_day_bias'}


# A day the weather model calls overcast that turns out sunny (2026-11-29:
# 100% cloud forecast, panels at five times the estimate all morning).
# Multiplying the rest of the day by the morning's ratio made past days worse
# - a sunny morning says little about an afternoon the forecast already had
# as sunny - so the estimate is instead pulled toward how clear the day is
# running, measured against the best each hour has done lately, and the pull
# fades hour by hour.
SURPLUS_MIN_RATIO = 1.5          # both hours at least this far over the estimate
SURPLUS_MIN_PREDICTED_W = 100.0
SURPLUS_MIN_BEST_WH = 300.0      # an hour must have a real clear-day mark to compare with
SURPLUS_BEST_DAYS = 14
SURPLUS_WEIGHT = 0.8             # pull for the first hour ahead
SURPLUS_DECAY = 0.8              # ...times this for each hour after it


def fit_intraday_solar_surplus(
    history: list[dict[str, Any]],
    weather: list[dict[str, Any]],
    coefficient: float,
    diurnal_shape: dict[int, float],
    *,
    now_ts: float,
    utc_offset_seconds: int = 0,
) -> dict[str, Any] | None:
    """The last two complete hours both made far more than the estimate.

    Returns how clear today is running (measured over the best that hour of
    day has made in the last fortnight, the lower of the two hours) and that
    best for every hour, or None. Battery level and grid charging are not
    conditions here: a full battery or a busy charger can only hold solar
    down, never push it above the estimate.
    """
    if not _finite(now_ts) or not _finite(coefficient) or coefficient <= 0:
        return None
    day = int((now_ts + utc_offset_seconds) // 86400)
    by_end = {int(w['ts']): w for w in weather
              if _finite(w.get('ts')) and w['ts'] <= now_ts}
    best: dict[int, float] = {}
    today: dict[int, tuple[float, float]] = {}
    for row in history:
        ts, measured = row.get('ts'), row.get('solar_wh')
        if not _finite(ts) or ts % 3600 or ts + 3600 > now_ts or not _finite(measured) or measured < 0:
            continue
        stamp = int(ts)
        hour = ((stamp + utc_offset_seconds) % 86400) // 3600
        age = day - (stamp + utc_offset_seconds) // 86400
        if 1 <= age <= SURPLUS_BEST_DAYS:
            best[hour] = max(best.get(hour, 0.0), float(measured))
            continue
        if age != 0 or row.get('history_complete') is not True or stamp in today:
            continue
        conditions = by_end.get(stamp + 3600)
        irradiance = conditions.get('solar_irradiance_w_m2', conditions.get('ghi_w_m2')) if conditions else None
        shape = diurnal_shape.get(hour, 1.0)
        if not _finite(irradiance) or not _finite(shape):
            continue
        today[stamp] = (float(measured), coefficient * irradiance * shape)
    last = int(now_ts // 3600) * 3600 - 3600
    clearness = 1.0
    for stamp in (last - 3600, last):
        hour = ((stamp + utc_offset_seconds) % 86400) // 3600
        measured, predicted = today.get(stamp, (0.0, 0.0))
        mark = best.get(hour, 0.0)
        if (predicted < SURPLUS_MIN_PREDICTED_W or mark < SURPLUS_MIN_BEST_WH
                or measured < SURPLUS_MIN_RATIO * predicted):
            return None
        clearness = min(clearness, measured / mark)
    return {'clearness': round(clearness, 4),
            'hour_best_w': {hour: round(value, 1) for hour, value in sorted(best.items())}}


def surplus_solar_w(base_w: float, surplus: dict[str, Any], local_hour: int, hours_ahead: int) -> float:
    """An hour's estimate on a day running sunnier than forecast: part of the
    way from the weather-based figure up to today's clearness, never down."""
    target = surplus['clearness'] * surplus['hour_best_w'].get(local_hour, 0.0)
    weight = SURPLUS_WEIGHT * SURPLUS_DECAY ** max(0, hours_ahead)
    return base_w + weight * max(0.0, target - base_w)
