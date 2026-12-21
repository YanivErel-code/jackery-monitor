"""
Open-Meteo wrapper for solar irradiance + cloud cover forecasts.

Open-Meteo is free, no API key required. We pull both *past* observations
(used to fit a per-device solar regression) and *future* hourly forecasts
(used to predict solar generation) in one call per weather model via
past_days + forecast_days. With two models configured (the default), the
rows are their hour-by-hour mean where both have the hour (see
WEATHER_MODEL).

Cache lives in-process with a TTL — forecasts don't change every minute and
the regression refit is also infrequent. A refresh costs one HTTP request
per configured model, about once an hour at the default cache TTL.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

import httpx

log = logging.getLogger("weather_client")

API_URL = "https://api.open-meteo.com/v1/forecast"
# Open-Meteo's geocoding API — also free, also no key. Used by the
# manual-location override UI on the Forecast tab so users who got
# bad GPS coords (or whose IP geolocation lied) can pick their city
# by name.
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"

# Reverse geocoding (lat/lon -> human place name). Open-Meteo doesn't
# offer reverse, so we use bigdatacloud's free reverse-geocode endpoint
# — no API key, no registration, CORS-friendly. Used to backfill the
# `label` on locations that were saved via geolocation or coords-only
# (where the user never typed a city name).
REVERSE_GEOCODE_URL = (
    "https://api.bigdatacloud.net/data/reverse-geocode-client"
)
# Which weather model Open-Meteo should answer from. Its default ("best
# match", the US GFS/HRRR models here) is a model's view of a grid cell, not
# a measurement at the site, and on cloudy days it can be far from what the
# panels see (overcast in the data while they produced clear-day output on
# 2026-11-26). Against seven months of panel output (2026-05 to 2026-11) the
# ECMWF model's sunlight tracked production best: typical daily miss 1.08 kWh
# in November against 1.56 for the default, 1.33 against 1.78 overall.
#
# A second model is averaged in, hour by hour: NOAA's National Blend of
# Models (NBM, hourly updates, radiation about 36 h ahead). Replayed as the
# forecasts were issued (2026-05-12 to 12-20, the app's own fits), the mean
# of the two missed the rest of the day's solar by 6.1% at 08:00 against 6.6%
# for ECMWF alone, 6.1 against 6.8 at 10:00 and 6.6 against 7.4 at noon,
# better in 7 of 8 months; the day-ahead total was unchanged (6.4 / 6.5%).
# NBM alone, HRRR, ECMWF at 9 km, and learned model weights did no better.
# Fog and late clearings that every model misses (2026-12-15, 12-20) remain.
#
# JACKERY_WEATHER_MODEL is a comma-separated list of Open-Meteo model names.
# The first must cover every hour (if it fails or answers with gaps, Open-
# Meteo's default is used, as before); each later one is averaged in for
# the hours where it has all three sunlight figures, and skipped if it
# fails. One name uses that model alone; an empty string, Open-Meteo's
# default.
WEATHER_MODEL = os.environ.get("JACKERY_WEATHER_MODEL", "ecmwf_ifs025,ncep_nbm_conus").strip()
_RADIATION = ("shortwave_radiation", "direct_radiation", "diffuse_radiation")
CACHE_TTL_S = 3600  # 1 hour
DEFAULT_PAST_DAYS = 14
DEFAULT_FORECAST_DAYS = 5

_cache: dict[str, tuple[float, dict]] = {}  # key -> (expires_at, data)
_cache_lock = threading.Lock()


def _models() -> list[str]:
    """The configured weather models, read at call time."""
    return [name.strip() for name in WEATHER_MODEL.split(",") if name.strip()]


def _cache_key(lat: float, lon: float, past_days: int, forecast_days: int,
               models: list[str] | None = None) -> str:
    # Round lat/lon so trivially-different coords hit the same cache entry.
    names = ",".join(_models() if models is None else models)
    return f"{round(lat, 3)}:{round(lon, 3)}:{past_days}:{forecast_days}:{names}"


async def fetch_irradiance(
    lat: float,
    lon: float,
    past_days: int = DEFAULT_PAST_DAYS,
    forecast_days: int = DEFAULT_FORECAST_DAYS,
) -> dict[str, Any]:
    """Return hourly GHI + cloud cover, past N days through forecast N days.

    Shape:
      {"hourly": [{"ts": int, "ghi_w_m2": float, "cloud_cover_pct": float,
                   "direct_w_m2": float, "diffuse_w_m2": float}, ...],
       "fetched_at": float, "lat": float, "lon": float}
    """
    if lat == 0 and lon == 0:
        # 0,0 is our sentinel for "unconfigured" (it's in the Atlantic anyway).
        return {"hourly": [], "fetched_at": 0.0, "lat": 0.0, "lon": 0.0,
                "error": "lat/lon not configured"}

    models = _models()
    key = _cache_key(lat, lon, past_days, forecast_days, models)
    now = time.time()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "shortwave_radiation,cloud_cover,direct_radiation,diffuse_radiation",
        "past_days": past_days,
        "forecast_days": forecast_days,
        "timezone": "auto",
        "timeformat": "unixtime",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            j = None
            blended: dict[int, list[str]] = {}
            model = ""
            if models:
                # The first model first; Open-Meteo's default if it is
                # unavailable or answers with gaps.
                try:
                    r = await client.get(API_URL, params={**params, "models": models[0]})
                    r.raise_for_status()
                    j = r.json()
                    if not _complete(j):
                        log.warning("weather model %s returned gaps; using the default", models[0])
                        j = None
                except Exception as error:
                    j = None
                    log.warning("weather model %s unavailable (%s); using the default",
                                models[0], str(error) or type(error).__name__)
                if j is not None:
                    model = models[0]
                    members = [(name, answer) for name in models[1:]
                               if (answer := await _fetch_member(client, params, name)) is not None]
                    try:
                        j, blended, used = _blend(j, members)
                    except Exception as error:      # a malformed answer: the first model alone
                        log.warning("weather models not averaged (%s)", str(error) or type(error).__name__)
                        blended, used = {}, []
                    if used:
                        model = "+".join([models[0], *used])
            if j is None:
                r = await client.get(API_URL, params=params)
                r.raise_for_status()
                j = r.json()
                if not isinstance(j, dict):
                    raise ValueError(f"unexpected answer from Open-Meteo: {type(j).__name__}")
        except Exception as e:
            # httpx timeout exceptions stringify to "" (e.g.
            # ConnectTimeout('')), and callers gate on
            # `if weather.get("error")` — an empty string is falsy, so the
            # failure was silently swallowed and the forecast served blank.
            # Always carry a meaningful message.
            msg = str(e) or f"{type(e).__module__}.{type(e).__name__}"
            log.warning("Open-Meteo fetch failed: %s", msg)
            # Serve the last-good cached weather (even past its TTL) so a
            # transient outage doesn't blank the forecast; flag it stale so
            # callers/UI can note it. Fall through to an error only when we
            # have no usable cache.
            with _cache_lock:
                stale = _cache.get(key)
            if stale and (stale[1].get("hourly")):
                data = dict(stale[1])
                data["stale"] = True
                data["stale_error"] = msg
                data["stale_age_s"] = round(now - float(data.get("fetched_at") or now), 1)
                log.info("weather: serving stale cache (%.0fs old) after fetch error",
                         data["stale_age_s"])
                return data
            # Serve the real last-good forecast persisted to the DB (future
            # hours) + real past observations. Survives restarts and gives
            # ACTUAL forecast data through outages up to the horizon length.
            db_served = _serve_from_db(now, past_days, lat, lon)
            if db_served:
                db_served["stale_error"] = msg
                log.info("weather: serving last-good DB forecast "
                         "(%.1fh old) — Open-Meteo down: %s",
                         db_served.get("stale_age_s", 0) / 3600.0, msg)
                return db_served
            # Nothing stored yet (cold start). Synthesize from the GHI
            # observations we persist: real past hours + a recent
            # per-local-hour climatology projected across the horizon.
            synth = _synthesize_from_observations(now, past_days,
                                                  forecast_days, lat, lon)
            if synth:
                synth["stale_error"] = msg
                log.info("weather: SYNTHETIC forecast from %d past observations "
                         "(Open-Meteo down: %s)", synth.pop("_n_obs", 0), msg)
                return synth
            return {"hourly": [], "fetched_at": now, "lat": lat, "lon": lon,
                    "error": msg}

    hourly = j.get("hourly") or {}
    times = hourly.get("time") or []
    ghi = hourly.get("shortwave_radiation") or []
    cloud = hourly.get("cloud_cover") or []
    # Sunlight split into direct and diffuse (both on the horizontal, and
    # summing to shortwave_radiation). Tilted panels gain far more from
    # direct sun than from diffuse light, so the forecaster fits them apart.
    direct = hourly.get("direct_radiation") or []
    diffuse = hourly.get("diffuse_radiation") or []
    rows = []
    for i, (t, g, c) in enumerate(zip(times, ghi, cloud, strict=False)):
        row = {"ts": int(t),
               "ghi_w_m2": float(g) if g is not None else 0.0,
               "cloud_cover_pct": float(c) if c is not None else 0.0}
        if i < len(direct) and i < len(diffuse) and direct[i] is not None and diffuse[i] is not None:
            row.update(direct_w_m2=float(direct[i]), diffuse_w_m2=float(diffuse[i]))
        rows.append(row)
    # Open-Meteo with timezone=auto returns the UTC offset for the lat/lon.
    # Stash it onto the location record so server-side "what's today" math
    # uses the user's local midnight, not the container's UTC midnight.
    utc_offset_seconds = j.get("utc_offset_seconds")
    timezone = j.get("timezone")
    if utc_offset_seconds is not None:
        try:
            import location as device_location
            device_location.update_timezone(int(utc_offset_seconds), timezone)
        except Exception as e:
            log.warning("could not persist timezone offset: %s", e)

    model = model or "best_match"
    out = {"hourly": rows, "fetched_at": now, "lat": lat, "lon": lon,
           "utc_offset_seconds": utc_offset_seconds, "timezone": timezone,
           "model": model}

    with _cache_lock:
        _cache[key] = (now + CACHE_TTL_S, out)
    log.info("weather: %d hours fetched (past %d / forecast %d days) for (%.3f,%.3f) tz=%s model=%s blended=%d",
             len(rows), past_days, forecast_days, lat, lon, timezone, model, len(blended))
    # Which source each stored hour came from: the first model plus the
    # models averaged into that hour, the first model alone elsewhere.
    base_model = model.split("+")[0]

    def tagged(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, "model": "+".join([base_model, *blended.get(row["ts"], [])])}

    # Persist PAST observations so a future learning job has the actual
    # GHI + cloud cover paired with the actual solar_w (samples table).
    # Skip future hours — those are predictions, not observations.
    cutoff_ts = int(now)
    past_obs = [r for r in rows if r["ts"] <= cutoff_ts]
    if past_obs:
        try:
            from energy_db import EnergyDB
            EnergyDB().upsert_weather_observations([tagged(r) for r in past_obs])
        except Exception as e:
            log.debug("weather observation persist failed: %s", e)

    # Persist the FUTURE forecast (the 5-day curve) so we can serve a real
    # last-good forecast from the DB — surviving restarts — when Open-Meteo
    # is unreachable. Refreshed (replaced) on every successful fetch.
    future_rows = [r for r in rows if r["ts"] > cutoff_ts]
    if future_rows:
        try:
            from energy_db import EnergyDB
            EnergyDB().replace_weather_forecast([tagged(r) for r in future_rows], cutoff_ts)
        except Exception as e:
            log.debug("weather forecast persist failed: %s", e)

    return out


def _complete(payload: dict) -> bool:
    """Whether a response carries sunlight for every hour it lists."""
    hourly = payload.get("hourly") or {}
    times, ghi = hourly.get("time") or [], hourly.get("shortwave_radiation") or []
    return bool(times) and len(ghi) == len(times) and all(value is not None for value in ghi)


async def _fetch_member(client: httpx.AsyncClient, params: dict, name: str) -> dict | None:
    """One model to average in, or None. A failure here never reaches the
    caller's fallbacks: the forecast then uses the first model alone."""
    try:
        r = await client.get(API_URL, params={**params, "models": name})
        r.raise_for_status()
        payload = r.json()
    except Exception as error:
        log.warning("weather model %s unavailable (%s); not averaged in",
                    name, str(error) or type(error).__name__)
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        log.warning("weather model %s answered with an error; not averaged in", name)
        return None
    return payload


def _at(hourly: dict, key: str, index: int) -> float | None:
    values = hourly.get(key) or []
    return values[index] if index < len(values) else None


def _blend(base: dict, members: list[tuple[str, dict]]) -> tuple[dict, dict[int, list[str]], list[str]]:
    """Average each member into the base response, hour by hour.

    An hour is averaged when the base and the member both carry all three
    sunlight figures (GHI, direct, diffuse) for it: the three together, so
    direct + diffuse still equals GHI, and with cloud cover. Elsewhere (past
    a member's horizon, a gap) the base keeps its own values. Hours are
    matched by timestamp, not by position. Returns the response with
    unsuffixed keys, {hour: members averaged into it}, and the members that
    contributed at least one hour."""
    hourly = base.get("hourly") or {}
    times = hourly.get("time") or []
    member_hours: list[tuple[str, dict[int, tuple[list[float], float | None]]]] = []
    for name, payload in members:
        theirs = payload.get("hourly") or {}
        by_ts = {}
        for index, ts in enumerate(theirs.get("time") or []):
            sun = [_at(theirs, key, index) for key in _RADIATION]
            if all(value is not None for value in sun):
                by_ts[int(ts)] = ([float(value) for value in sun], _at(theirs, "cloud_cover", index))
        member_hours.append((name, by_ts))
    out = {key: list(values) if isinstance(values, list) else values for key, values in hourly.items()}
    blended: dict[int, list[str]] = {}
    for index, ts in enumerate(times):
        own = [_at(hourly, key, index) for key in _RADIATION]
        if any(value is None for value in own):
            continue
        found = [(name, by_ts[int(ts)]) for name, by_ts in member_hours if int(ts) in by_ts]
        if not found:
            continue
        for k, key in enumerate(_RADIATION):
            out[key][index] = (float(own[k]) + sum(sun[k] for _, (sun, _) in found)) / (len(found) + 1)
        clouds = [c for c in [_at(hourly, "cloud_cover", index), *(cloud for _, (_, cloud) in found)]
                  if c is not None]
        if clouds and index < len(out.get("cloud_cover") or []):
            out["cloud_cover"][index] = sum(clouds) / len(clouds)
        blended[int(ts)] = [name for name, _ in found]
    contributed = {name for names in blended.values() for name in names}
    used = [name for name, _ in members if name in contributed]
    return {**base, "hourly": out}, blended, used


def clear_cache() -> None:
    """Drop cached forecasts. Mostly for tests."""
    with _cache_lock:
        _cache.clear()


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    return s[len(s) // 2] if s else 0.0


def _stored_row(o: dict[str, Any]) -> dict[str, Any]:
    """A stored observation as a weather row, with the direct/diffuse
    split when the hour was stored with it."""
    row = {"ts": int(o["ts"]),
           "ghi_w_m2": float(o["ghi_w_m2"] or 0.0),
           "cloud_cover_pct": float(o["cloud_cover_pct"] or 0.0)}
    if o.get("direct_w_m2") is not None and o.get("diffuse_w_m2") is not None:
        row.update(direct_w_m2=float(o["direct_w_m2"]), diffuse_w_m2=float(o["diffuse_w_m2"]))
    return row


def _serve_from_db(now: float, past_days: int, lat: float,
                   lon: float) -> dict[str, Any] | None:
    """Serve the real last-good forecast persisted to the DB when the live
    API is down: stored future hours (still ahead of `now`) + real past
    observations for the solar-coefficient fit. Returns None when no
    forecast has been stored yet (cold start). Real data — only `stale`,
    not `synthetic`."""
    try:
        import location as loc_mod
        from energy_db import EnergyDB
    except Exception:
        return None
    try:
        db = EnergyDB()
        future, fetched_at = db.get_weather_forecast(since_ts=int(now))
        if not future:
            return None
        since = int(now) - max(int(past_days), 10) * 86400
        obs = db.list_weather_observations(since_ts=since)
    except Exception as e:
        log.debug("DB forecast serve failed: %s", e)
        return None
    tz = loc_mod.get_tz_offset() or 0
    past = [_stored_row(o) for o in obs if int(o["ts"]) <= int(now)]
    return {"hourly": past + future, "fetched_at": float(fetched_at or now),
            "lat": lat, "lon": lon,
            "utc_offset_seconds": tz, "timezone": None,
            "stale": True,
            "stale_age_s": round(now - float(fetched_at or now), 1)}


def _synthesize_from_observations(now: float, past_days: int,
                                  forecast_days: int, lat: float,
                                  lon: float) -> dict[str, Any] | None:
    """Fallback forecast built entirely from data we already persist, for
    when the live weather API is down.

    Uses the `weather_observations` table (real hourly GHI we recorded on
    past successful fetches): the real past hours let the forecaster fit
    its solar coefficient, and a per-local-hour GHI *climatology* (median
    of recent observations) projected across the horizon gives a
    recent-typical-day future curve. This keeps the forecast (and the
    solar-charge controller) alive through a multi-hour/day Open-Meteo
    outage instead of collapsing to an empty/`k≈0` forecast.

    Returns None when there are no observations to work from.
    """
    try:
        import location as loc_mod
        from energy_db import EnergyDB
    except Exception:
        return None
    tz = loc_mod.get_tz_offset() or 0
    since = int(now) - max(int(past_days), 10) * 86400
    try:
        obs = EnergyDB().list_weather_observations(since_ts=since)
    except Exception as e:
        log.debug("synthetic weather: obs read failed: %s", e)
        return None
    if not obs:
        return None

    # Real past hours (observations are already ts <= now).
    past_rows = [_stored_row(o) for o in obs if int(o["ts"]) <= int(now)]

    # Per-local-hour climatology (median) over the observation window.
    from collections import defaultdict
    ghi_by_h: dict[int, list[float]] = defaultdict(list)
    cloud_by_h: dict[int, list[float]] = defaultdict(list)
    for o in obs:
        lh = ((int(o["ts"]) + tz) % 86400) // 3600
        ghi_by_h[lh].append(float(o["ghi_w_m2"] or 0.0))
        cloud_by_h[lh].append(float(o["cloud_cover_pct"] or 0.0))
    ghi_clim = {h: _median(v) for h, v in ghi_by_h.items()}
    cloud_clim = {h: _median(v) for h, v in cloud_by_h.items()}

    # Future hours: next whole hour .. now + forecast_days, filled from
    # the climatology for each local hour-of-day.
    start = (int(now) // 3600 + 1) * 3600
    end = int(now) + int(forecast_days) * 86400
    fut_rows = []
    t = start
    while t <= end:
        lh = ((t + tz) % 86400) // 3600
        fut_rows.append({"ts": t,
                         "ghi_w_m2": round(ghi_clim.get(lh, 0.0), 1),
                         "cloud_cover_pct": round(cloud_clim.get(lh, 0.0), 1)})
        t += 3600
    if not fut_rows:
        return None

    return {"hourly": past_rows + fut_rows, "fetched_at": now,
            "lat": lat, "lon": lon,
            "utc_offset_seconds": tz, "timezone": None,
            "synthetic": True, "stale": True, "_n_obs": len(obs)}


async def geocode(query: str, *, count: int = 5) -> dict[str, Any]:
    """Free-text city / place name → list of candidate locations.

    Returns:
      {"results": [
         {"name":..., "admin1":..., "country":..., "latitude":..., "longitude":...},
         ...
      ]}

    On error returns {"results": [], "error": "..."}. We deliberately
    keep the shape stable so the UI can render an empty list rather
    than crashing on transient network failures.
    """
    q = (query or "").strip()
    if not q:
        return {"results": []}
    # Cap count: Open-Meteo allows 1-100; UI shows ~5 typeahead rows.
    # Use an explicit None check so callers can pass 0 (which we clamp
    # up to 1) without falling back to the default of 5.
    if count is None:
        count = 5
    count = max(1, min(int(count), 10))
    params = {
        "name": q,
        "count": count,
        "language": "en",
        "format": "json",
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            r = await client.get(GEOCODE_URL, params=params)
            r.raise_for_status()
            j = r.json()
        except Exception as e:
            log.warning("Open-Meteo geocode failed for %r: %s", q, e)
            return {"results": [], "error": str(e)}

    raw = j.get("results") or []
    out: list[dict[str, Any]] = []
    for item in raw:
        try:
            out.append({
                "name": str(item.get("name") or ""),
                "admin1": str(item.get("admin1") or ""),  # state/province
                "country": str(item.get("country") or ""),
                "latitude": float(item["latitude"]),
                "longitude": float(item["longitude"]),
                "timezone": str(item.get("timezone") or ""),
            })
        except (KeyError, TypeError, ValueError):
            # Skip malformed rows rather than failing the whole call.
            continue
    return {"results": out}


async def reverse_geocode(latitude: float,
                          longitude: float) -> str | None:
    """Reverse geocode (lat, lon) -> short human place name like
    "Almaden Valley" or "San Jose". Uses bigdatacloud's free
    reverse-geocode-client endpoint (no key, no registration). Returns
    None on any failure — caller should treat the label as optional."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(REVERSE_GEOCODE_URL, params={
                "latitude": float(latitude),
                "longitude": float(longitude),
                "localityLanguage": "en",
            })
            r.raise_for_status()
            j = r.json()
    except Exception as e:
        log.debug("reverse geocode failed for (%.4f, %.4f): %s",
                  latitude, longitude, e)
        return None
    # Prefer locality (neighborhood) > city > principalSubdivision (state).
    # bigdatacloud occasionally returns the state name in `locality` for
    # remote coords, so we keep all three rather than picking the first.
    name = (j.get("locality") or j.get("city")
            or j.get("principalSubdivision") or None)
    return str(name).strip() if name else None
