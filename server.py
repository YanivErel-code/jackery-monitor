"""
Jackery 5000 Plus Monitor — local web app.

FastAPI backend that:
  • talks to the device through a pluggable backend (mock / docker bridge)
  • polls battery / power / output status every 10 s
  • exposes a JSON API + WebSocket stream
  • keeps an in-memory ring buffer of the last N samples for the UI chart

Backend selection (env vars):
  BACKEND=mock              -> synthetic telemetry, no hardware
  BACKEND=bridge            -> talks to bridge.py over TCP (host bridge proxies the Jackery cloud)
  BRIDGE_URL=host:port      -> bridge endpoint (default host.docker.internal:8766)
  JACKERY_MOCK=1            -> shorthand for BACKEND=mock

Run:    python server.py
Mock:   JACKERY_MOCK=1 python server.py
Docker: see docker-compose.yml
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from math import isfinite
from pathlib import Path
from typing import Any, TypedDict

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import advisor_routes
import alerts
import api_auth
import apns
import app_update
import auth
import automation
import backoff as _backoff
import backup
import backup_creds
import backup_discover
import charge_rate
import cost as cost_module
import energy_db
import forecast_drift
import forecast_guard
import forecaster
import full_charge
import inverter_watchdog
import kasa_client
import kasa_creds
import lg_thinq
import lg_thinq_routes
import live_feed
import location as device_location
import rescue
import safe_log
import settings as user_settings
import smart_charge
import solar_charge
import ui_overview
import weather_client
from automation import AutomationEngine, AutomationError
from cloud_client import PACK_CACHE_TTL_S
from dashboard_cache import DashboardCache, today_read_executor
from device_client import (
    DeviceClient,
    DeviceClientError,
    DeviceInfo,
    device_type_for,
    make_client,
)
from energy_db import EnergyDB
from kasa_devices import KasaRegistry

safe_log.install("%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jackery-monitor")
# An install link's path carries its token: never in the access log.
logging.getLogger("uvicorn.access").addFilter(app_update.RedactLinkTokens())
# httpx logs every request URL at INFO, and the path of a push request is
# the phone's push token; hpack and h2 (HTTP/2, used for Apple push) log
# every header at DEBUG. Our own modules log what matters without them.
for _chatty in ("httpx", "httpcore", "hpack", "h2"):
    logging.getLogger(_chatty).setLevel(logging.WARNING)

# ---------- config ----------
WEB_DIR = Path(__file__).parent / "web"
# Live chart shows the last N hours by appending one in-memory sample per
# LIVE_CHART_INTERVAL_S (independent of how often we poll the bridge — the
# poll cadence is for the energy aggregator and live KPIs). The deque is
# sized for exactly that span; the chart label and storage agree.
LIVE_CHART_HOURS = 6
LIVE_CHART_INTERVAL_S = 60
HISTORY_LIMIT = (LIVE_CHART_HOURS * 3600) // LIVE_CHART_INTERVAL_S
# Per-expansion-battery refresh cadence. The bridge subscribes to MQTT
# SubDevicePropertyChange pushes and serves packs from memory, so the
# server can poll the bridge every iteration cheaply — there's no cloud
# HTTP cost. Setting this to 0 means "every poll iteration".
BATTERY_PACK_REFRESH_S = 0
# DB persistence cadence: one five-minute observation per pack, only
# when the bridge reports a new receipt timestamp. Receipt provenance
# is stored separately from monitor observation time.
BATTERY_PACK_DB_PERSIST_S = 300
# Local hour-of-day for the daily Claude advisor review. Lives in
# user_settings ("advisor_trigger_hour") so it's editable from the
# Settings page without a container restart. Env-var fallback
# (JACKERY_ADVISOR_HOUR) handled automatically by settings.py.

# When the forecaster's behavior changes in a way that invalidates older
# saved predictions, bump this timestamp to the deploy time of the fix.
# The /api/forecast/accuracy endpoint exposes a "post-fix" summary using
# this as a `made_at` floor so the dashboard headline reflects current
# model behavior instead of being dragged down by stale rows that age
# out over 14 days. Most recent bump: align hourly weather intervals and
# account for the partial first forecast hour. Set conservatively after
# the expected deployment time so pre-deploy predictions stay excluded.
# Override via env var when shipping new fixes if updating in code is
# inconvenient.
FORECASTER_BREAKING_CHANGE_TS = int(
    os.environ.get("JACKERY_FORECASTER_CUTOFF_TS", "1790184600")
)

# When cloud telemetry hasn't been refreshed by the bridge in this many
# seconds we surface a WebSocket alert + sticky banner so the user
# notices BEFORE the watchdog auto-recovers. 8 min is a hair under the
# bridge watchdog's 10min restart threshold — gives the user a heads-up
# while recovery is still pending, not after the fact. Skips when the
# user has paused polling or the session is in contested cooldown.
CLOUD_STALL_ALERT_S = 8 * 60

# Cloudy-tomorrow guard horizon for solar_charge: how far ahead the
# with-diversion forecast's minimum SOC must stay above comfort_low
# before the controller is allowed to divert. 36h covers tonight + the
# whole next day's recharge + into the following evening, so an evening
# car-charge decision "sees" a forecast-cloudy tomorrow instead of
# assuming a sunny refill.
SC_GUARD_HORIZON_S = 36 * 3600

# Per-browser "viewing this Jackery" preference. Independent of the bridge's
# active-device (which the worker manages), so two browsers can look at
# different Jackerys at the same time without stomping each other. Plain
# device_id stored in the cookie — server validates against the current
# account's known devices on every read, so a stale cookie just falls back
# to the bridge-active view.
VIEW_DEVICE_COOKIE = "view_device_id"
VIEW_DEVICE_COOKIE_TTL_S = 365 * 24 * 3600


# ---------- app state ----------
class AppState:
    def __init__(self) -> None:
        self.client: DeviceClient = make_client()
        self.smart_charge_wake = asyncio.Event()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.device: DeviceInfo | None = None
        self.energy = EnergyDB()
        self.dashboard_cache = DashboardCache()
        self.today_dashboard_cache = DashboardCache(ttl_s=10, executor=today_read_executor)
        self.last_status: dict[str, Any] | None = None
        self.last_update_ts: float | None = None
        self.history: deque[dict[str, Any]] = deque(maxlen=HISTORY_LIMIT)
        # Last append timestamp so we sample the live chart exactly every
        # LIVE_CHART_INTERVAL_S regardless of how fast we poll the bridge.
        self.last_history_ts: float = 0.0
        # Set the first time we hydrate the deque from the energy DB after
        # startup so a container restart doesn't blank the chart.
        self.history_hydrated: bool = False
        self.connection_status = "disconnected"   # disconnected | scanning | connecting | connected | error
        self.connection_error: str | None = None
        self.no_readings_shown = False   # open pages were told that readings stopped
        self.low_battery_alerted = False
        # Edge-triggered flag for the cloud-stalled alert. Fires the first
        # time we detect cloud telemetry has been stale beyond
        # CLOUD_STALL_ALERT_S; resets when fresh telemetry returns. Without
        # this we'd spam an alert every poll cycle once the bridge stalls.
        self.cloud_stalled_alerted = False
        self.poll_task: asyncio.Task | None = None
        # WebSocket -> {view_id, auth_token} captured at connect time.
        # `view_id` may be None for clients that haven't picked a device
        # (they default to bridge-active). `auth_token` uniquely
        # identifies a browser session — used by /api/view/select_device
        # to bump ONLY the requester's WSes when their cookie changes,
        # without disturbing other browsers that happened to share the
        # same prior view selection. Each broadcast renders status once
        # per unique view_id and fans out to the matching clients.
        self.ws_clients: dict[WebSocket, dict[str, str | None]] = {}
        self.last_source: str | None = None
        self.last_cloud_meta: dict | None = None
        # Frozen readings already marked, per device: (up to when, confirmed).
        self.stuck_synced: dict[str, tuple[int, bool]] = {}
        self.frozen_settled_minute = 0
        self.account_generation = 0
        # Per-expansion-battery cache. Refreshed every BATTERY_PACK_REFRESH_S
        # by the poll loop so the UI gets near-realtime per-pack SOC without
        # hammering the cloud. Populated only when the active device has
        # at least one expansion battery.
        # Per-device pack cache. Keys are device SNs; values are the cloud's
        # raw pack-list shape. Devices without expansion packs (e.g. the
        # HomePower 3000) just stay missing from the dict so the UI knows
        # to hide the card for them.
        self.battery_packs_by_sn: dict[str, list[dict]] = {}
        self.last_packs_ts_by_sn: dict[str, float] = {}
        # Last DB-persist timestamp, separate from in-memory cache refresh.
        self.last_packs_db_ts_by_sn: dict[str, float] = {}
        self.last_packs_db_source_ts_by_sn: dict[str, float] = {}
        self.battery_pack_meta_by_sn: dict[str, dict] = {}
        self.packs_refresh_lock_by_sn: dict[str, asyncio.Lock] = {}
        # Last advisor-review timestamp per device, so the daily loop
        # doesn't re-fire on container restart within the same window.
        self.last_advisor_run_by_sn: dict[str, float] = {}
        self.advisor_task: asyncio.Task | None = None
        # Per-device fire-and-forget review job state. Reviews can run
        # 60-180s under adaptive thinking + multi-turn tool calls, well
        # past Cloudflare/proxy timeouts, so /api/algorithm/review_now
        # returns 202 immediately and the UI polls /review_status.
        # Shape: device_sn -> {status, started_at, finished_at, result, error}.
        self.advisor_jobs: dict[str, dict[str, Any]] = {}
        # Battery-SOC automation engine — rules persisted to /data/automation.json,
        # evaluated each poll cycle, edge-triggered so a rule fires once per
        # threshold crossing instead of every single poll. Each successful
        # firing writes an audit row via record_automation_fire so the
        # Automation tab's "View history" view + duration calculations have
        # a real persisted log to work from.
        self.automation: AutomationEngine = AutomationEngine(
            firing_recorder=self.energy.record_automation_fire,
        )
        # Dead-man rescue watchdog state, keyed by device SN. Tracks the
        # last FRESH main-unit SOC so the poll loop can fire the rescue
        # plug blind when a unit goes silent after being seen critically
        # low (2026-07-14: the unit died with its frozen telemetry still
        # reading above the automation rule's threshold).
        self.rescue_by_sn: dict[str, rescue.RescueState] = {}
        # Saved Kasa device registry — devices the user has manually added &
        # tested. Rule editor picks from this list instead of asking for an
        # IP each time.
        self.kasa: KasaRegistry = KasaRegistry()
        # ---------- in-process caches ----------
        # All four caches below are read/written exclusively from the
        # FastAPI/asyncio event loop on a single Python process. There's
        # no second thread or process touching them, so plain dict ops
        # are atomic and no asyncio.Lock is needed. If the deploy ever
        # moves to gunicorn-with-workers the caches go from "shared
        # in-process" to "per-worker" — which would change semantics, not
        # just safety, so we'd revisit then.
        # Per-device live-chart history cache for views other than the
        # bridge-active device. _VIEW_HISTORY_TTL_S TTL.
        self.view_history_cache: dict[tuple[int, str], tuple[float, list[dict]]] = {}
        # Auto-probe (model/capacity inference) per device_sn —
        # populated by the discovery flow and read by the GET endpoint
        # that exposes them. `auto_probe_in_flight` is the dedup set
        # so a slow probe doesn't get re-launched if the user clicks
        # "scan" again before the first one finishes.
        self.auto_probe_results: dict[str, dict[str, Any]] = {}
        self.auto_probe_in_flight: set[str] = set()
        # Anthropic /v1/models response cache so the model picker UI doesn't
        # round-trip the API on every page load. {ts, models}.
        self.anthropic_models_cache: dict[str, Any] = {"ts": 0.0, "models": []}
        self.openai_models_cache: dict[str, Any] = {"ts": 0.0, "models": []}

    @property
    def backend(self) -> str:
        return self.client.backend_name

    def reset_live_history(self) -> None:
        """Clear the in-memory live-chart deque + flags so the poll loop
           re-hydrates from the energy DB for whichever device is now active."""
        self.history.clear()
        self.last_history_ts = 0.0
        self.history_hydrated = False
        self.view_history_cache.clear()


state = AppState()


# ---------- connection flow ----------
async def connect_device() -> bool:
    state.connection_status = "scanning"
    state.connection_error = None
    await broadcast_status("status")

    try:
        ok, info, err = await state.client.connect()
    except Exception as e:
        log.exception("connect raised")
        state.connection_status = "error"
        state.connection_error = f"{type(e).__name__}: {e}"
        await broadcast_status("status")
        return False

    if not ok:
        state.connection_status = "error"
        state.connection_error = err or "connect failed"
        log.warning(state.connection_error)
        await broadcast_status("status")
        return False

    _sync_cloud_metadata()
    state.device = info
    state.connection_status = "connected"
    state.connection_error = None
    log.info("Connected via %s backend: %s", state.backend,
             info.name if info else "?")
    await broadcast_status("status")
    return True


def _rescue_host_for(device_sn: str) -> str | None:
    """Kasa host to fire for a dead-man rescue: borrow the plug from the
    user's enabled grid-ON automation rule for this device, or else the grid
    plug smart charge runs, so there is no second config to drift. Smart charge
    replaces such rules: without its plug the rescue had none to fire (main at
    3% on 1 January 2027). Test and off mode leave that plug alone. A laundry or
    manual hold on it still blocks the ON (kasa_client.set_state)."""
    try:
        for r in state.automation.list_rules():
            if not r.get("enabled", True) or r.get("action") != "on":
                continue
            sn = r.get("jackery_device_sn")
            if sn and sn != device_sn:
                continue
            if r.get("kasa_host"):
                return r["kasa_host"]
    except Exception as e:
        log.debug("rescue: rule lookup failed: %s", e)
    try:
        cfg = smart_charge.get_config(device_sn)
        if cfg.get("mode") == "active":
            return cfg.get("kasa_device_host") or None
    except Exception as e:
        log.debug("rescue: smart charge lookup failed: %s", e)
    return None


def _rescue_hold(device_sn: str, plan: smart_charge.Plan, cfg: dict[str, Any]) -> None:
    """After a rescue the planner keeps the plug on until the main unit has
    recovered, whatever it would do by its own plan (made from the SYSTEM's SOC,
    which can look fine while the main unit is nearly empty)."""
    st = state.rescue_by_sn.get(device_sn)
    if (cfg["mode"] != "active" or plan.action == "on"
            or not rescue.recovering(st, cfg.get("kasa_device_host"))):
        return
    plan.action = "on"
    plan.reason = (f"emergency charge: the main unit is at {st.last_fresh_main:.0f}%; "
                   f"charging until it is back at {rescue.CLEAR_SOC_PCT:.0f}%")
    plan.remaining_charge_seconds = None        # the duration budget does not apply
    plan.retained_charge_until_ts = None
    plan.extension_active = False


RESCUE_NO_PLUG_LOG_S = 600


async def _rescue_tick(entries: dict[str, Any]) -> None:
    """Dead-man rescue watchdog (2026-07-14 incident). Watches the MAIN unit's
    battery_percent — the number on the device — NOT system SOC (the inverter
    shuts down while system still reads ~12%, so a system-SOC trigger below that
    is unfireable live). If a unit was last seen at or below
    rescue.ARM_MAIN_SOC_PCT and then goes silent for rescue.STALE_FIRE_S, fire
    its grid plug BLIND: the NAS, router, and plug are on the UPS, so the toggle
    works while the unit itself is dark. Runs every tick against the newest
    entries the bridge sent — their `ts` freezes at death, which is exactly the
    silence signal we need, and it freezes too when the bridge itself is gone."""
    rescue_now = time.time()
    for r_sn, r_entry in entries.items():
        if _is_home_device(r_sn):
            continue
        r_t = (r_entry or {}).get("telemetry") or {}
        if r_t.get("measurement_suspect") or _measurement_suspect(r_sn):
            continue
        r_st = state.rescue_by_sn.setdefault(
            r_sn, rescue.RescueState())
        r_why = rescue.decide(
            rescue_now, (r_entry or {}).get("ts"),
            r_t.get("battery_percent"), r_st)
        if not r_why:
            continue
        r_host = _rescue_host_for(r_sn)
        if not r_host:
            if rescue_now - r_st.last_no_plug_ts >= RESCUE_NO_PLUG_LOG_S:
                r_st.last_no_plug_ts = rescue_now
                log.warning("rescue watchdog: would fire (%s) for %s but neither "
                            "an enabled grid-ON rule nor smart charge in active "
                            "mode names a grid plug", r_why, r_sn)
            continue
        try:
            await kasa_client.set_state(r_host, True)
        except Exception as e:
            # Don't latch — retry every tick until it lands.
            log.warning("rescue watchdog: Kasa ON failed for %s "
                        "(%s), retrying next tick: %s",
                        r_sn, r_host, e)
            continue
        rescue.mark_fired(r_st, r_why, rescue_now, r_host)
        log.warning(
            "RESCUE FIRED (%s) for %s: main last seen %.0f%% "
            "(%.0fs ago) -> %s ON",
            r_why, r_sn, r_st.last_fresh_main or -1,
            rescue_now - r_st.last_fresh_ts, r_host)
        try:
            state.energy.record_automation_fire(
                rule_id="rescue-watchdog",
                rule_name=f"Rescue watchdog ({r_why})",
                action="on", kasa_host=r_host, jackery_sn=r_sn,
                soc_at_fire=float(r_st.last_fresh_main or 0),
                operator="<=",
                threshold=rescue.ARM_MAIN_SOC_PCT,
            )
        except Exception as e:
            log.debug("rescue firing audit write failed: %s", e)


async def poll_loop() -> None:
    # Cap at 5 min so a transient outage doesn't slow the recovery once
    # the bridge / network comes back. Matches the kasa reconciler base.
    bo = _backoff.LoopBackoff(max_s=5 * 60)
    while True:
        base_s = user_settings.get("poll_interval_s")
        try:
            # Auto-reconnect if we're not connected (e.g. bridge was down at startup,
            # or the container raced ahead of the host bridge). Without this we'd
            # sit forever with is_connected=False and never poll again.
            if not state.client.is_connected and state.backend != "mock":
                log.info("poll_loop: client not connected, attempting reconnect...")
                ok = await connect_device()
                if not ok:
                    bo.record_failure()
                    await asyncio.sleep(bo.next_sleep(base_s))
                    continue

            status_dict = await state.client.poll()
            _sync_cloud_metadata()  # Capabilities remain meaningful with no telemetry.

            # Always pull the latest DeviceInfo from the client even if telemetry
            # is briefly None (e.g. just after select_device clears the cache).
            new_dev = getattr(state.client, "device_info", None)
            if new_dev is not None and (
                state.device is None
                or getattr(state.device, "device_sn", None) != getattr(new_dev, "device_sn", None)
            ):
                state.reset_live_history()
                state.device = new_dev
                await broadcast_status("status")

            if status_dict:
                ts = time.time()
                # Strip and stash source metadata before storing telemetry.
                source = status_dict.pop("_source", None)
                cloud_meta = status_dict.pop("_cloud", None)
                state.last_source = source
                state.last_cloud_meta = cloud_meta
                state.last_status = status_dict
                state.last_update_ts = ts
                _sync_measurement_quality(ts)

                # Cloud-stall alerting: two distinct conditions, both
                # surfaced as one-shot banner alerts so the user notices.
                #
                # (1) Persistent session contention: another client (phone
                #     app, second bridge instance) is bouncing our token.
                #     contested_consecutive >= 3 means we've cooled down
                #     and retried three times in a row without success —
                #     not transient. User needs to sign the contender out.
                # (2) Generic stall: telemetry stale > CLOUD_STALL_ALERT_S
                #     for any other reason (hung HTTP, network loss).
                #     Watchdog will auto-restart at the 10min mark but the
                #     user wants to know before that.
                #
                # Edge-triggered via state.cloud_stalled_alerted so each
                # episode produces exactly one alert; resets on recovery.
                if cloud_meta and isinstance(cloud_meta, dict):
                    cloud_age = cloud_meta.get("age_s")
                    cloud_state = cloud_meta.get("state")
                    contested_count = (cloud_meta.get("contested_consecutive")
                                        or 0)
                    paused = cloud_state == "paused"
                    persistent_contention = contested_count >= 3
                    is_stale = bool(cloud_meta.get("frozen_devices")) or (cloud_age is not None
                                and cloud_age >= CLOUD_STALL_ALERT_S
                                and not paused
                                and cloud_state != "contested")
                    should_alert = persistent_contention or is_stale
                    if should_alert and not state.cloud_stalled_alerted:
                        state.cloud_stalled_alerted = True
                        if persistent_contention:
                            msg = (
                                f"Cloud session contested {contested_count}× "
                                "in a row. Another client is taking the "
                                "session — likely the Jackery phone app. "
                                "Sign out of the app to restore live "
                                "telemetry."
                            )
                            log.error("persistent contention alert: "
                                       "consecutive=%d", contested_count)
                        else:
                            msg = ("Frozen battery measurements detected; automatically "
                                   "reconnecting the cloud session. Cached HTTP replies "
                                   "are not proof of recovery." if cloud_meta.get("frozen_devices") else (
                                f"Cloud telemetry stalled "
                                f"({int((cloud_age or 0) // 60)}m old, "
                                f"state={cloud_state}). Bridge watchdog "
                                "will auto-restart at 10m; you may also "
                                "hit /api/resume_polling."
                            ))
                            log.warning(
                                "cloud-stall alert: age=%.0fs state=%s",
                                cloud_age or 0, cloud_state,
                            )
                        await broadcast({
                            "type": "alert",
                            "data": {"level": "warning", "message": msg},
                        })
                    elif not should_alert and state.cloud_stalled_alerted:
                        state.cloud_stalled_alerted = False
                        log.info(
                            "cloud-stall recovered: age=%.0fs state=%s",
                            cloud_age or 0, cloud_state,
                        )

                # Log unknown model_codes ONCE per process so server logs
                # become a contribution channel — paste the warning into
                # a PR adding the model to models.json.
                _flag_unknown_models(cloud_meta)

                # Persist the device-reported UTC offset (`uo` field) so
                # _start_of_day buckets "today" at the user's local
                # midnight even when no location/Open-Meteo is configured.
                # No-op if location already has the same offset.
                # With a location set, its time zone decides the offset and
                # follows daylight saving; the device's own number does not.
                tz_off = status_dict.get("utc_offset_seconds")
                if (tz_off is not None and not device_location.get_timezone_name()
                        and tz_off != device_location.get_tz_offset()):
                    try:
                        device_location.update_timezone(int(tz_off))
                    except Exception as e:
                        log.debug("uo persist failed: %s", e)

                # Energy aggregation: integrate W over time per device.
                # The bridge polls every Jackery device on the account, so
                # we get telemetry for non-active ones via cloud_meta. Without
                # this, switching to (say) the HomePower 3000 would show
                # "Today: 0 kWh" because samples were only ever written
                # while it was the active device.
                dev = state.device
                dev_sn = dev.device_sn if dev and dev.device_sn else None
                cloud = cloud_meta or {}
                devs_telemetry_all = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
                cloud_devices = (cloud.get("devices") or []) if isinstance(cloud, dict) else []

                # Write samples for every device the bridge has telemetry for.
                samples_to_write: list[tuple] = []
                for other_sn, entry in devs_telemetry_all.items():
                    other_t = (entry or {}).get("telemetry") or {}
                    if not other_t:
                        continue
                    meta = next(
                        (d for d in cloud_devices
                         if str(d.get("device_sn")) == str(other_sn)),
                        {},
                    )
                    samples_to_write.append(
                        (other_sn, other_t, meta.get("name"),
                         meta.get("model_code"), (entry or {}).get("ts"))
                    )
                # The active device's status_dict may carry richer fields
                # than its devices_telemetry mirror — write it explicitly
                # if the loop above didn't already.
                if dev_sn and dev_sn not in devs_telemetry_all:
                    samples_to_write.append(
                        (dev_sn, status_dict,
                         getattr(dev, "name", None),
                         getattr(dev, "model_code", None), ts)
                    )
                for sn, t, name, model_code, frame_ts in samples_to_write:
                    if t.get("measurement_suspect") or _measurement_suspect(sn):
                        continue
                    state.energy.upsert_device(sn, name, model_code, None)
                    # Home REST powers describe grid/load boundaries, not battery
                    # input/output. Never integrate unknowns as portable zero W.
                    if _is_home_device(sn):
                        continue
                    # Default AC recovery to the Explorer 5000 Plus only;
                    # the Device tab can override this per device.
                    try:
                        await _inverter_watchdog_tick(
                            sn, t, model_code, frame_ts)
                    except Exception as e:
                        log.debug("inverter_watchdog tick failed for %s: %s",
                                   sn, e)
                    # If the solar-charge controller has the plug ON for
                    # this device, estimate the diverted_w as the JUMP
                    # in output_w above the pre-toggle house-load
                    # baseline. fit_load_profile subtracts this before
                    # learning demand patterns. See the helper's
                    # docstring for why we use the delta-from-baseline
                    # method vs. the configured car_load_w.
                    diverted_w = _solar_charge_current_diverted_w(
                        sn, current_output_w=float(t.get("output_power_w") or 0))
                    state.energy.record(
                        sn, ts,
                        float(t.get("input_power_w") or 0),
                        float(t.get("output_power_w") or 0),
                        int(t.get("battery_percent") or 0),
                        solar_w=float(t.get("solar_input_w") or 0),
                        ac_input_w=float(t.get("ac_input_w") or 0),
                        solar_charge_diverted_w=diverted_w,
                        source_ts=frame_ts,
                        soc_source_ts=t.get("soc_source_ts"),
                        soc_source=t.get("soc_source"),
                    )

                # Hydrate the live chart from the energy DB on the first
                # successful poll after startup, so the chart shows the
                # last LIVE_CHART_HOURS even immediately after a restart.
                if dev_sn and not _is_home_device(dev_sn) and not state.history_hydrated:
                    try:
                        past = state.energy.history(
                            dev_sn,
                            hours=LIVE_CHART_HOURS,
                            bucket_s=LIVE_CHART_INTERVAL_S,
                        )
                        for p in past:
                            state.history.append(_energy_db_row_to_chart_point(p))
                        log.info("Live chart hydrated with %d historical points (last %dh)",
                                 len(past), LIVE_CHART_HOURS)
                    except Exception as e:
                        log.warning("history hydrate failed: %s", e)
                    state.history_hydrated = True

                # Per-expansion-battery refresh. Refresh packs for every
                # device on the account, not just the bridge-active one,
                # so per-browser views of secondary devices show the same
                # pack rows the bridge-active view would. The bridge
                # serves these from its MQTT push cache so a no-op
                # refresh is essentially free.
                pack_sns = {sn for sn, *_ in samples_to_write}
                if dev_sn:
                    pack_sns.add(dev_sn)
                for pack_sn in pack_sns:
                    await _refresh_packs_for(pack_sn, ts)

                # Append a live sample once per LIVE_CHART_INTERVAL_S so the
                # chart's x-axis spacing is stable (the bridge poll cadence
                # is independent and faster).
                if (not status_dict.get("measurement_suspect") and not _data_stuck(dev_sn)
                        and not _is_home_device(dev_sn)
                        and ts - state.last_history_ts >= LIVE_CHART_INTERVAL_S):
                    state.history.append({
                        "ts": ts,
                        "battery_percent": status_dict["battery_percent"],
                        "input_power_w": status_dict["input_power_w"],
                        "output_power_w": status_dict["output_power_w"],
                    })
                    state.last_history_ts = ts
                await broadcast_status("telemetry")

                threshold = user_settings.get("low_battery_threshold")
                bp = status_dict["battery_percent"]
                # Compare the threshold against SYSTEM SOC (capacity-
                # weighted across main + packs), not the main unit's
                # reported `battery_percent`. On a 6-pack rig the main
                # can read 23% while the system is at 16% — alerting on
                # main means we'd miss the real "battery is critically
                # low" moment. _system_soc_pct returns main_pct
                # unchanged on single-unit devices.
                active_sn = state.device.device_sn if state.device else None
                active_model_code = getattr(state.device, "model_code", None) if state.device else None
                bp_system = (_system_soc_pct(float(bp), active_sn, active_model_code)
                             if bp is not None and not _measurement_suspect(active_sn) else None)
                if bp_system is not None and bp_system <= threshold and not state.low_battery_alerted:
                    state.low_battery_alerted = True
                    await broadcast({
                        "type": "alert",
                        "data": {"level": "warning",
                                 "message": f"Battery low: {bp_system:.0f}%"},
                    })
                elif bp_system is not None and bp_system > threshold + 5:
                    state.low_battery_alerted = False

                # Run automation rules. The bridge polls every Jackery device
                # so rules can target any of them, not just the active one;
                # we build a {device_sn: soc} dict from cloud_meta and let
                # the engine pick each rule's target.
                #
                # Use SYSTEM SOC (capacity-weighted across main + every
                # expansion pack), not the main unit's `battery_percent`.
                # On a 6-pack rig the main pack runs ~6-7pp ahead of (or
                # behind) the system during BMS rebalancing, so a "<20%"
                # rule against main reads 23% while the system is actually
                # at 16% — rule never fires when it should. Same bug class
                # as the forecaster slope-fit issue we fixed 2026-05-06,
                # different consumer.
                cloud = cloud_meta or {}
                devs_telemetry = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
                model_code_by_sn = {
                    str(d.get("device_sn")): (
                        int(d.get("model_code")) if d.get("model_code") is not None else None
                    )
                    for d in (cloud.get("devices") or [])
                    if d.get("device_sn") is not None
                }
                soc_by_sn: dict[str, float] = {}
                for sn, entry in devs_telemetry.items():
                    t = (entry or {}).get("telemetry") or {}
                    bp_dev = t.get("battery_percent")
                    if bp_dev is not None and not _is_home_device(sn) and not _measurement_suspect(sn):
                        soc_by_sn[sn] = _system_soc_pct(
                            float(bp_dev), sn, model_code_by_sn.get(str(sn)),
                        )
                # Always include the active device too (for legacy rules
                # without an explicit jackery_device_sn). active_sn /
                # active_model_code already computed in the low-battery
                # alert block above; reuse.
                if (active_sn and bp is not None and active_sn not in soc_by_sn
                        and not _is_home_device(active_sn) and not _measurement_suspect(active_sn)):
                    soc_by_sn[active_sn] = _system_soc_pct(
                        float(bp), active_sn, active_model_code,
                    )
                if soc_by_sn:
                    try:
                        fired = await state.automation.evaluate(soc_by_sn, active_sn=active_sn)
                        for rule in fired:
                            await broadcast({
                                "type": "automation_fired",
                                "data": {
                                    "id": rule.get("id"),
                                    "name": rule.get("name"),
                                    "action": rule.get("action"),
                                    "kasa_alias": rule.get("kasa_alias"),
                                    "kasa_host": rule.get("kasa_host"),
                                    "jackery_device_sn": rule.get("jackery_device_sn"),
                                    "jackery_device_name": rule.get("jackery_device_name"),
                                    "last_fired": rule.get("last_fired"),
                                },
                            })
                    except Exception as e:
                        log.warning("automation evaluate failed: %s", e)


            await _rescue_tick((state.last_cloud_meta or {}).get("devices_telemetry") or {})
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.exception("Poll loop error: %s", e)
        try:
            await _tell_pages_about_readings()
        except Exception:
            log.exception("open pages could not be told about missing readings")

        # Re-read each iteration so a settings change applies on the next
        # cycle (instead of at restart).
        await asyncio.sleep(bo.next_sleep(base_s))


# ---------- WebSocket fan-out ----------
async def broadcast(message: dict[str, Any]) -> None:
    """Send the same payload to every connected client. Use for global
    events (alerts, automation_fired) where every browser sees the same
    thing. For status/telemetry use `broadcast_status` so each client
    gets their per-view render."""
    if not state.ws_clients:
        return
    payload = json.dumps(message)
    dead: list[WebSocket] = []
    for ws in state.ws_clients:
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        state.ws_clients.pop(ws, None)


async def broadcast_status(message_type: str = "status") -> None:
    """Render `serialize_status` per unique view_device_id and fan out
    to the matching clients. Memoizes by view so we render once even
    when several browsers share the same selection (the common case)."""
    if not state.ws_clients:
        return
    rendered: dict[str | None, str] = {}
    dead: list[WebSocket] = []
    for ws, info in list(state.ws_clients.items()):
        view_id = info.get("view_id")
        if view_id not in rendered:
            rendered[view_id] = json.dumps({
                "type": message_type,
                "data": await asyncio.to_thread(serialize_status, view_device_id=view_id),
            })
        try:
            await ws.send_text(rendered[view_id])
        except Exception:
            dead.append(ws)
    for ws in dead:
        state.ws_clients.pop(ws, None)


def _sync_cloud_metadata() -> None:
    snapshot = getattr(state.client, "last_status", None) or {}
    cloud = snapshot.get("cloud")
    if isinstance(cloud, dict):
        state.last_cloud_meta = cloud


def _measurement_suspect(device_sn: str | None) -> bool:
    if not device_sn:
        return False
    cloud = state.last_cloud_meta or {}
    entry = (cloud.get("devices_telemetry") or {}).get(device_sn) or {}
    return bool((entry.get("telemetry") or {}).get("measurement_suspect")
                or (entry.get("measurement_health") or {}).get("suspect")
                or device_sn in (cloud.get("frozen_devices") or [])
                or (state.device and state.device.device_sn == device_sn
                    and (state.last_status or {}).get("measurement_suspect")))


def _data_stuck(device_sn: str | None) -> dict[str, float | None] | None:
    """While Jackery's cloud repeats an old snapshot: when that began and the
    latest real reading. None while readings are live. The bridge notices
    within minutes (live_feed); a freeze confirmed from missing energy
    (measurement_health) counts too. This decides what is shown and which
    readings are learned from. Charging decisions still wait for the
    confirmed kind, and see the same readings as before until then."""
    if not device_sn or _is_home_device(device_sn):
        return None
    entry = ((state.last_cloud_meta or {}).get("devices_telemetry") or {}).get(device_sn) or {}

    def stamp(value: object) -> float | None:
        usable = isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value > 0
        return float(value) if usable else None

    feed = entry.get("live_feed") or {}
    since = stamp(feed.get("stuck_since"))
    suspect = _measurement_suspect(device_sn)
    if since is None and not suspect:
        return None
    unchanged = stamp((entry.get("measurement_health") or {}).get("unchanged_since")) if suspect else None
    last_real = stamp(feed.get("last_real_ts")) if since is not None else None
    return {"since": since or unchanged, "last_real_ts": last_real or unchanged}


def _no_readings(now: float) -> dict[str, Any] | None:
    """When no reading at all has come in for a while, whatever the cause: the
    bridge does not answer, or the poll loop fails. A missed poll changes nothing
    else, so without this the last reading stays on the screen as if it were live
    (19 hours on 31 December 2026) and the "lost contact" alert is never sent."""
    last = state.last_update_ts
    if state.backend == "mock" or not last or now - last < live_feed.QUIET_S:
        return None
    return {"since": last, "last_real_ts": last, "cause": "no_readings"}


def _shown_stuck(device_sn: str | None) -> dict[str, Any] | None:
    """What the screen and the alerts are told about old readings. For display
    only: charging decisions and learning have their own checks."""
    lost, stuck = _no_readings(time.time()), _data_stuck(device_sn)
    if lost and stuck:
        # The cloud was repeating itself before contact was lost.
        return {**lost, "since": stuck["since"] or lost["since"],
                "last_real_ts": stuck["last_real_ts"] or lost["last_real_ts"]}
    return lost or stuck


async def _tell_pages_about_readings() -> None:
    """Pages get a message with each reading. When those stop, they need one that says so."""
    lost = _no_readings(time.time()) is not None
    if lost == state.no_readings_shown:
        return
    state.no_readings_shown = lost
    if lost:
        log.warning("No readings from the battery for %.0f s", time.time() - (state.last_update_ts or 0))
    else:
        log.info("Readings from the battery are back")
    await broadcast_status("status")


def _data_stuck_text(stuck: dict[str, Any]) -> str:
    last = stuck.get("last_real_ts")
    if stuck.get("cause") == "no_readings" and last:
        return ("No live readings since "
                f"{ui_overview.reading_time(last, time.time(), device_location.get_tz_offset() or 0)}.")
    if not last:
        return "Jackery's cloud is stuck. The readings here are old."
    when = ui_overview.reading_time(last, time.time(), device_location.get_tz_offset() or 0)
    return f"Jackery's cloud is stuck. Last real reading {when}."


# How long after a freeze its readings stay in place. The planner looks back
# two and a half hours (energy_db.planning_evidence); taking minutes away from
# it earlier would change charging decisions.
FROZEN_SETTLE_S = 3 * 3600


def _sync_measurement_quality(now: float) -> None:
    """Keep frozen readings out of the learning and, in the end, out of the
    data. Runs on every poll, works once a minute, and never raises: the
    rules and the rescue after it must run whatever happens here."""
    entries = (state.last_cloud_meta or {}).get("devices_telemetry") or {}
    for device_sn in entries:
        try:
            _mark_frozen_readings(device_sn, now)
        except Exception:
            log.exception("frozen readings could not be marked")
    if int(now) // 60 == state.frozen_settled_minute:
        return
    state.frozen_settled_minute = int(now) // 60
    try:
        for device_sn in state.energy.settle_frozen_periods(now - FROZEN_SETTLE_S):
            _forget_measurement_caches(device_sn)
            log.info("Set aside the readings of an earlier freeze")
    except Exception:
        log.exception("frozen readings could not be set aside")


def _mark_frozen_readings(device_sn: str, now: float) -> None:
    """While the cloud is stuck: note the period and skip it in learning. Once
    the freeze is confirmed, set its readings aside at once, as decisions no
    longer use them then."""
    stuck = _data_stuck(device_sn)
    if stuck is None:
        state.stuck_synced.pop(device_sn, None)
        return
    confirmed = _measurement_suspect(device_sn)
    end = (int(now) // 60 + 1) * 60
    if state.stuck_synced.get(device_sn) == (end, confirmed):
        return
    state.stuck_synced[device_sn] = (end, confirmed)
    start = stuck["since"]
    if start is None or not 0 <= start <= now:
        start = now
    if not confirmed:
        reason = "Jackery's cloud repeated an old snapshot"
        noted = state.energy.note_frozen_period(device_sn, start, end, reason=reason)
        if noted is not None:
            state.energy.auto_exclude_learning_interval(device_sn, noted, end, reason=reason)
        return
    reason = "Confirmed frozen cloud measurements"
    result = state.energy.quarantine_frozen_period(device_sn, start, end, reason=reason)
    if result is None:
        return
    # The hours at both ends keep some real minutes; no charge or drain rate
    # may be learned across the gap between them.
    state.energy.auto_exclude_learning_interval(device_sn, result["start_ts"], end, reason=reason)
    if result["archived_rows"]:
        _forget_measurement_caches(device_sn)
        if state.device and state.device.device_sn == device_sn:
            state.reset_live_history()
        log.warning("Quarantined frozen measurements: start=%d end=%d rows=%d",
                    result["start_ts"], result["end_ts"], result["archived_rows"])


def _forget_measurement_caches(device_sn: str) -> None:
    state.dashboard_cache.clear()
    state.today_dashboard_cache.clear()
    state.view_history_cache.clear()
    _param_fit_cache.pop((device_sn, "_history"), None)
    _charge_rate_cache.pop((state.account_generation, device_sn), None)


def _portable_control_ready(device_sn: str | None) -> bool:
    """Background physical actions require a known portable capability."""
    _sync_cloud_metadata()
    if _is_home_device(device_sn):
        return False
    if state.backend == "mock":
        return True
    if state.device and state.device.device_sn == device_sn:
        return getattr(state.device, "api_family", "portable") == "portable"
    return any(str(d.get("device_sn")) == str(device_sn) and d.get("api_family", "portable") == "portable"
               for d in (state.last_cloud_meta or {}).get("devices") or [])


def _is_home_device(device_sn: str | None = None) -> bool:
    """Explicit API capability metadata, independent of portable model codes."""
    if device_sn is None:
        device_sn = state.device.device_sn if state.device else None
    cloud = state.last_cloud_meta or {}
    for d in cloud.get("devices") or []:
        if str(d.get("device_sn")) == str(device_sn):
            return d.get("api_family") == "home" or bool(d.get("read_only"))
    if state.device and state.device.device_sn == device_sn:
        if state.device.device_type == "home" or getattr(state.device, "read_only", False):
            return True
    # Covers the startup interval before system discovery has completed.
    return cloud.get("api_family") == "home"


def _home_telemetry(device_sn: str | None) -> dict:
    if state.device and state.device.device_sn == device_sn:
        return state.last_status or {}
    entry = ((state.last_cloud_meta or {}).get("devices_telemetry") or {}).get(device_sn) or {}
    return entry.get("telemetry") or {}


def _require_portable_device(device_sn: str | None = None) -> None:
    if _is_home_device(device_sn):
        raise HTTPException(501, "Jackery Home supports monitoring only; portable controls and forecasts are unavailable")


def _capacity_hints(device_sn: str | None) -> tuple[int | None, int | None]:
    """Look up (main_wh, pack_wh) from the device's model_code so
    `prediction_accuracy()` and `smart_charge_analytics()` can capacity-
    weight the actual SOC to match the (system-weighted) predicted.
    Returns (None, None) for unknown devices — callers fall back to
    main-only behavior."""
    if not device_sn or _is_home_device(device_sn):
        return (None, None)
    dev_meta = next(
        (d for d in state.energy.list_devices()
         if d.get("device_sn") == device_sn),
        None,
    )
    if not dev_meta:
        return (None, None)
    model_code = dev_meta.get("model_code")
    return (forecaster.battery_capacity_wh(model_code),
            forecaster.expansion_pack_capacity_wh(model_code))


def _system_soc_pct(main_pct: float, device_sn: str | None,
                    model_code: int | None = None) -> float:
    """Combined SOC across the main unit + every cached expansion pack
    *for the given device*, weighted by capacity. Devices without packs
    return main_pct unchanged so single-unit setups (e.g. HomePower 3000)
    behave exactly as before.
    """
    if _is_home_device(device_sn):
        return main_pct
    packs = state.battery_packs_by_sn.get(device_sn or "", []) if device_sn else []
    if not packs:
        return main_pct
    main_wh = forecaster.battery_capacity_wh(model_code)
    pack_wh = forecaster.expansion_pack_capacity_wh(model_code)
    total_wh = main_wh + len(packs) * pack_wh
    if total_wh <= 0:
        return main_pct
    stored = main_pct * main_wh / 100.0
    for p in packs:
        rb = p.get("rb")
        if rb is not None:
            stored += float(rb) * pack_wh / 100.0
    return max(0.0, min(100.0, stored / total_wh * 100.0))


def _total_capacity_wh(device_sn: str | None,
                       model_code: int | None = None) -> int | None:
    """Total system capacity for a device, including expansion packs.

    Resolution order:
      1. Manual override on the devices row (set via the Device tab).
      2. Auto-derived from the cached battery_packs list when the device
         is the active one — main + N x pack capacity. This is the new
         hands-off path; users with packs no longer have to set the
         override explicitly.
      3. Spec capacity for the model (no expansion packs assumed).
    """
    if _is_home_device(device_sn):
        value = _home_telemetry(device_sn).get("capacity_wh")
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value > 0 else None
    if device_sn:
        override = state.energy.get_capacity_override(device_sn)
        if override:
            return int(override)
    main_wh = forecaster.battery_capacity_wh(model_code)
    packs = state.battery_packs_by_sn.get(device_sn or "", []) if device_sn else []
    if packs:
        pack_wh = forecaster.expansion_pack_capacity_wh(model_code)
        return main_wh + len(packs) * pack_wh
    return main_wh


def _pack_count_for(device_sn: str | None) -> int:
    """Number of expansion packs attached to this device (0 if none).
    Threaded into forecaster.fit_drain_model / build_forecast so the
    per-pack BMS/balancing baseline is attributed correctly.

    Reads the live in-memory cache first; if the cache is empty for
    this SN but the DB has persisted pack rows, fall back to the DB
    count. Otherwise a hydrate-skip / cache-wipe / cold-start edge
    case could silently zero out pack_count and disable the per-pack
    drain correction. The advisor flagged this exact scenario on
    2026-05-24T17:39: rendered header showed '0 expansion packs' while
    the drain model (which reads the same source from a different code
    path) saw 5 packs."""
    if not device_sn:
        return 0
    cached = len(state.battery_packs_by_sn.get(device_sn, []))
    if cached > 0:
        return cached
    try:
        db_rows = state.energy.latest_battery_packs(device_sn)
    except Exception:
        return 0
    if db_rows:
        log.info("_pack_count_for: cache empty for %s but DB has %d "
                 "packs — using DB count (cache will re-seed on next "
                 "refresh tick)", device_sn, len(db_rows))
        return len(db_rows)
    return 0


def _grid_carries_home(device_sn: str | None) -> bool:
    return smart_charge.get_config(device_sn).get("ac_input_excludes_load") is True


EnergyDB.grid_carries_home = staticmethod(_grid_carries_home)


def _grid_w(telemetry: dict, device_sn: str | None) -> float | None:
    """Power being bought from the grid right now: the battery's AC input
    plus, on a bypass device, the home loads the grid carries meanwhile."""
    ac = telemetry.get("ac_input_w")
    if ac is None or ac <= energy_db.GRID_ON_W or not _grid_carries_home(device_sn):
        return ac
    return ac + float(telemetry.get("output_power_w") or 0)


def _in_progress_savings_row() -> dict | None:
    """A synthetic energy_db.history row covering [last_db_record, now]
    so the cost display reflects current grid/output use without waiting
    for the next 2s poll to land in the DB.

    Returns None if there's no recent telemetry or the gap is large
    enough that linear interpolation would be wrong (>60s)."""
    t = state.last_status
    if not t or not state.last_update_ts:
        return None
    now = time.time()
    dt = now - state.last_update_ts
    if dt <= 0 or dt > 60:
        return None
    h = dt / 3600.0
    return {
        "ts": int(now),  # tagged with "now" so rate_at picks the correct TOU slot
        "output_wh":   float(t.get("output_power_w") or 0) * h,
        "input_wh":    float(t.get("input_power_w") or 0) * h,
        "solar_wh":    float(t.get("solar_input_w") or 0) * h,
        "ac_input_wh": float(t.get("ac_input_w") or 0) * h,
        "grid_wh": float(_grid_w(t, state.device.device_sn if state.device else None) or 0) * h,
    }


def _decorate_totals_with_savings(totals: dict, device_sn: str, *, energy_store=None,
                                 today_only=False) -> dict:
    """Add today_savings + lifetime_savings + cost_plan to a totals dict.

    The yearly SQL scan is expensive. Dashboard callers share a short
    cache and perform this work on a read-only worker connection."""
    try:
        db = energy_store if energy_store is not None else state.energy
        plan = cost_module.get_plan()
        tz_offset = int(device_location.get_tz_offset() or 0)
        from energy_db import _start_of_day
        today_since = _start_of_day(int(time.time()))
        today_hist = [r for r in db.history(device_sn, hours=24, bucket_s=3600)
                      if (r.get("ts") or 0) >= today_since]
        life_hist = [] if today_only else db.history(device_sn, hours=24 * 365, bucket_s=3600)
        # Tack on the in-progress sliver — covers grid/output activity
        # since the last DB record() call when this aggregate is built.
        # Dashboard totals refresh at most every 30s; live SOC/power
        # updates remain independent of this historical-cost cache.
        in_progress = (_in_progress_savings_row()
                       if state.device and state.device.device_sn == device_sn else None)
        if in_progress:
            today_hist.append(in_progress)
            if not today_only:
                life_hist.append(in_progress)
        totals["today_savings"] = cost_module.today_savings(today_hist, plan, tz_offset)
        if not today_only:
            totals["lifetime_savings"] = cost_module.lifetime_savings(life_hist, plan, tz_offset)
        totals["cost_plan"] = {"type": plan["type"],
                               "currency": plan.get("currency", "USD")}
    except Exception as e:
        log.debug("cost decoration failed: %s", e)
    return totals


def _cached_today_totals(device_sn: str, *, wait=False,
                         account_generation: int | None = None) -> dict | None:
    generation = state.account_generation if account_generation is None else account_generation
    key = ("today", generation, device_sn, energy_db._start_of_day(int(time.time())))
    reader = state.energy.readonly_reader()
    decorate = _decorate_totals_with_savings
    return state.today_dashboard_cache.get(
        key, lambda: decorate(reader.today_totals(device_sn), device_sn,
                              energy_store=reader, today_only=True), wait=wait,
    )


def _cached_energy_totals(device_sn: str, *, wait=False,
                          account_generation: int | None = None) -> dict | None:
    # Generation keeps delayed reads from a previous cloud account out
    # of the new account. Midnight cannot reuse yesterday's "today".
    generation = state.account_generation if account_generation is None else account_generation
    key = ("energy", generation, device_sn,
           energy_db._start_of_day(int(time.time())))
    reader = state.energy.readonly_reader()
    decorate = _decorate_totals_with_savings
    return state.dashboard_cache.get(
        key, lambda: decorate(reader.totals(device_sn), device_sn, energy_store=reader),
        wait=wait,
    )


def _record_packs_or_keep_cache(device_sn: str, packs: list, ts: float) -> None:
    """Cache writer for battery_packs that's resilient to transient
    cloud blips.

    The Jackery cloud sometimes returns an empty pack list with no
    error during warm-up (right after auth, during MQTT subscribe,
    occasional API hiccups). A naive `state.battery_packs_by_sn[sn] =
    packs` overwrites a populated cache with [], which then:
      - wipes the advisor's pack_count (forecast drain model regresses)
      - hides the Battery Packs card in the UI
      - makes _total_capacity_wh fall back to the override or model
        default, missing pack capacity

    Heuristic for treating an empty result as genuine vs transient:
      - cache already empty AND DB has no pack rows for this SN → record
        empty (this is a single-unit device like the HomePower 3000)
      - cache already empty AND DB has pack rows → transient blip;
        re-seed the cache from DB instead of recording empty
      - cache has packs → ALWAYS treat empty as transient; keep cache

    The last case means a user who physically removes packs has to
    restart the container OR clear the DB rows to drop the cache —
    that's an acceptable trade for not flickering on every cloud blip.
    """
    if packs:
        state.battery_packs_by_sn[device_sn] = packs
        state.last_packs_ts_by_sn[device_sn] = ts
        return
    existing = state.battery_packs_by_sn.get(device_sn)
    if existing:
        log.debug("battery_packs: RPC returned empty for %s but cache "
                  "has %d packs — treating as transient, keeping cache",
                  device_sn, len(existing))
        return
    try:
        db_rows = state.energy.latest_battery_packs(device_sn)
    except Exception:
        db_rows = []
    if db_rows:
        log.info("battery_packs: RPC returned empty for %s, cache empty "
                 "but DB has %d packs — re-seeding cache from DB",
                 device_sn, len(db_rows))
        state.battery_packs_by_sn[device_sn] = [
            _db_pack_to_cloud_shape(r) for r in db_rows
        ]
        state.last_packs_ts_by_sn[device_sn] = ts
        return
    # No cache, no DB rows — this device genuinely has no packs.
    state.battery_packs_by_sn[device_sn] = []
    state.last_packs_ts_by_sn[device_sn] = ts


def _pack_metadata(device_sn: str, ts: float) -> dict:
    """Receipt age is independent of the monitor's latest observation."""
    meta = dict(state.battery_pack_meta_by_sn.get(device_sn, {}))
    received = meta.get("fetched_at")
    try:
        received = float(received)
        if not isfinite(received) or received <= 0:
            received = None
    except (TypeError, ValueError):
        received = None
    age = max(0.0, ts - received) if received is not None else None
    meta.update(fetched_at=received, age_s=age,
                stale=bool(meta.get("stale") or age is None or age >= PACK_CACHE_TTL_S))
    return meta


async def _refresh_packs_for(device_sn: str, ts: float, *,
                             force_refresh: bool = False) -> None:
    # Polling and manual API refreshes share one writer per device.
    lock = state.packs_refresh_lock_by_sn.setdefault(device_sn, asyncio.Lock())
    async with lock:
        await _refresh_packs_unlocked(device_sn, ts, force_refresh=force_refresh)


async def _refresh_packs_unlocked(device_sn: str, ts: float, *,
                                 force_refresh: bool = False) -> None:
    """Pull the latest expansion-pack telemetry for `device_sn` and
    update the in-memory cache + (throttled) the energy DB. Throttled
    per-SN by BATTERY_PACK_REFRESH_S; on failure we deliberately do
    NOT advance the per-device timestamp so the next tick retries
    immediately rather than waiting a full refresh window."""
    if _measurement_suspect(device_sn):
        state.battery_pack_meta_by_sn.setdefault(device_sn, {}).update(
            stale=True, observed_at=ts, error="Frozen cloud measurements; retaining last-known packs")
        return
    last_ts = state.last_packs_ts_by_sn.get(device_sn, 0.0)
    if not force_refresh and ts - last_ts < BATTERY_PACK_REFRESH_S:
        return
    rpc = getattr(state.client, "_rpc", None)
    if rpc is None:
        return
    try:
        kwargs = {"device_sn": device_sn}
        if force_refresh:
            kwargs["force_refresh"] = True
        result = await rpc("get_battery_packs", **kwargs)
        ts = max(ts, time.time())  # observe after an HTTP refresh completes
    except Exception as e:
        ts = max(ts, time.time())
        meta = state.battery_pack_meta_by_sn.setdefault(device_sn, {})
        meta.update(stale=True, error=str(e), observed_at=ts)
        log.warning("battery_packs refresh failed for %s: %s", device_sn, e)
        return
    if _measurement_suspect(device_sn) or (result or {}).get("measurement_suspect"):
        state.battery_pack_meta_by_sn.setdefault(device_sn, {}).update(
            stale=True, observed_at=ts, error="Frozen cloud measurements; retaining last-known packs")
        return
    err = (result or {}).get("error")
    packs = (result or {}).get("packs") or []
    source_ts = (result or {}).get("fetched_at")
    if _is_home_device(device_sn):
        state.battery_pack_meta_by_sn[device_sn] = {
            "fetched_at": source_ts, "source": (result or {}).get("source"),
            "stale": bool((result or {}).get("stale")), "error": err, "observed_at": ts}
        if not err and not (result or {}).get("stale"):
            state.battery_packs_by_sn[device_sn] = packs
            state.last_packs_ts_by_sn[device_sn] = ts
        return
    previous_meta = state.battery_pack_meta_by_sn.get(device_sn, {})
    if not packs and not state.battery_packs_by_sn.get(device_sn):
        # Re-seeding from history must restore its provenance too.
        rows = state.energy.latest_battery_packs(device_sn)
        if rows:
            state.battery_packs_by_sn[device_sn] = [
                _db_pack_to_cloud_shape(r) for r in rows]
            previous_meta = {"fetched_at": rows[0].get("source_ts"),
                             "source": rows[0].get("source"),
                             "stale": True}
    if not packs and state.battery_packs_by_sn.get(device_sn):
        # An empty cloud response is a known transient blip. It provides
        # no new measurements for the packs we keep displaying.
        state.battery_pack_meta_by_sn[device_sn] = {
            **previous_meta, "stale": True, "observed_at": ts,
            "error": err or "empty pack response; retaining last-known readings",
        }
        return
    state.battery_pack_meta_by_sn[device_sn] = {
        "fetched_at": source_ts,
        "source": (result or {}).get("source"),
        "stale": bool((result or {}).get("stale")),
        "observed_at": ts,
        "error": err,
    }
    state.battery_pack_meta_by_sn[device_sn] = _pack_metadata(device_sn, ts)
    source_ts = state.battery_pack_meta_by_sn[device_sn]["fetched_at"]
    previous_source = previous_meta.get("fetched_at")
    if source_ts and previous_source and source_ts < previous_source:
        state.battery_pack_meta_by_sn[device_sn] = previous_meta
        return  # a concurrent RPC already supplied a newer snapshot
    if source_ts is None and previous_source:
        state.battery_pack_meta_by_sn[device_sn].update(
            fetched_at=previous_source, source=previous_meta.get("source"))
    if err:
        if err != previous_meta.get("error"):
            log.warning("battery_packs RPC error for %s: %s", device_sn, err)
        return
    if state.battery_pack_meta_by_sn[device_sn]["stale"]:
        return  # retain last-known UI state; do not manufacture a new reading
    if packs:
        # Strip BMS sensor garbage at ingestion so it doesn't flow into
        # the cache, the DB, or the advisor's analysis. Bad pack temps
        # in particular have shown up as 4C and 135C — impossibilities
        # the sensor would never produce if it were working. Drop them;
        # downstream code already handles missing values gracefully.
        packs = _sanitize_pack_telemetry(packs)
    _record_packs_or_keep_cache(device_sn, packs, ts)
    if packs:
        # A successful RPC can still be serving the same cache entry.
        # Unknown source times stay unknown and are not recorded as fresh.
        last_db = state.last_packs_db_ts_by_sn.get(device_sn, 0.0)
        last_source = state.last_packs_db_source_ts_by_sn.get(device_sn, 0.0)
        if source_ts and source_ts > last_source and ts - last_db >= BATTERY_PACK_DB_PERSIST_S:
            state.energy.record_battery_packs(
                device_sn, packs, int(ts), source_ts=source_ts,
                source=(result or {}).get("source"))
            state.last_packs_db_ts_by_sn[device_sn] = ts
            state.last_packs_db_source_ts_by_sn[device_sn] = source_ts


def _energy_db_row_to_chart_point(p: dict) -> dict:
    """Rename the energy_db.history columns into the live-chart shape
    the frontend expects. Used by both the startup hydrate path and
    the per-view history fetch."""
    return {
        "ts": p["ts"],
        "battery_percent": p["battery_pct"] or 0,
        "input_power_w": p["input_w"] or 0,
        "output_power_w": p["output_w"] or 0,
    }


_VIEW_HISTORY_TTL_S = 30


def _view_history(device_sn: str | None) -> list[dict]:
    """Live-chart points for a non-bridge-active view. Hydrated from the
    energy DB and cached for _VIEW_HISTORY_TTL_S so the broadcast loop
    doesn't requery on every tick."""
    if not device_sn:
        return []
    generation = state.account_generation
    key = (generation, device_sn)
    now = time.time()
    cached = state.view_history_cache.get(key)
    if cached and now - cached[0] < _VIEW_HISTORY_TTL_S:
        return cached[1]
    try:
        rows = state.energy.readonly_reader().history(
            device_sn, hours=LIVE_CHART_HOURS, bucket_s=LIVE_CHART_INTERVAL_S,
        )
        out = [_energy_db_row_to_chart_point(p) for p in rows]
        if generation != state.account_generation:
            return []
        state.view_history_cache[key] = (now, out)
        return out
    except Exception as e:
        log.debug("view history hydrate for %s failed: %s", device_sn, e)
        return []


def serialize_status(view_device_id: str | None = None) -> dict[str, Any]:
    """Build the WS/REST status payload.

    `view_device_id` is the per-browser cookie value indicating which
    Jackery this client wants to see. When it matches the bridge-active
    device (or is missing/unknown), we return the same rich response we
    always have. When it points at a different device on the account, we
    synthesize the response from cached per-device data: telemetry from
    `cloud_meta.devices_telemetry`, packs from the per-device cache, live
    history from the energy DB. The bridge polls every device on every
    tick, so all this data is fresh.

    `cloud.selected_device_id` in the response is overridden with the
    chosen view so the frontend's `activeJackeryDevice()` reflects the
    per-browser selection without other code changes.
    """
    generation = state.account_generation
    cloud_src = state.last_cloud_meta or {}
    bridge_active_id = cloud_src.get("selected_device_id")
    bridge_active_sn = state.device.device_sn if state.device else None

    # Resolve the view override against currently-known devices. A stale
    # cookie pointing at a device that's no longer on the account just
    # falls through to the bridge-active view.
    view_meta: dict | None = None
    if view_device_id and str(view_device_id) != str(bridge_active_id or ""):
        for d in (cloud_src.get("devices") or []):
            if str(d.get("device_id")) == str(view_device_id):
                view_meta = d
                break

    if view_meta is None:
        device_info = state.device.to_dict() if state.device else None
        view_sn = bridge_active_sn
        view_id = bridge_active_id
        telemetry = state.last_status
        view_packs = state.battery_packs_by_sn.get(view_sn or "", [])
        history = list(state.history)
        model_code = getattr(state.device, "model_code", None)
    else:
        view_sn = str(view_meta.get("device_sn") or "") or None
        view_id = str(view_meta["device_id"])
        device_info = {
            "name": view_meta.get("name") or view_meta.get("model_name"),
            "address": "cloud",
            "rssi": 0,
            "model_code": view_meta.get("model_code"),
            "device_sn": view_sn,
            "device_type": view_meta.get("device_type") or device_type_for(view_meta.get("model_code")),
            "api_family": view_meta.get("api_family", "portable"),
            "read_only": bool(view_meta.get("read_only", False)),
        }
        devs_t = (cloud_src.get("devices_telemetry") or {})
        entry = devs_t.get(view_sn) or {}
        telemetry = entry.get("telemetry")
        view_packs = state.battery_packs_by_sn.get(view_sn or "", [])
        history = _view_history(view_sn)
        model_code = view_meta.get("model_code")

    is_home = _is_home_device(view_sn)
    if device_info and is_home:
        device_info = {**device_info, "api_family": "home", "read_only": True, "device_type": "home"}
    # Augment telemetry with the precomputed system SOC so the SOC card
    # renders the right number on the very first paint (no main→system
    # flash). Falls back to the raw telemetry untouched when the device
    # has no expansion packs (e.g. HomePower 3000).
    if telemetry and is_home:
        telemetry = {**telemetry, "soc_scope": "system", "capacity_wh": _total_capacity_wh(view_sn)}
        history = []
    elif telemetry and view_packs:
        main_pct = telemetry.get("battery_percent")
        if main_pct is not None:
            sys_pct = _system_soc_pct(float(main_pct), view_sn, model_code)
            telemetry = {**telemetry,
                         "main_soc_pct": main_pct,
                         "system_soc_pct": sys_pct,
                         # System capacity (main + every cached expansion pack)
                         # so the UI can synthesize an ETA from net W + remaining
                         # Wh without having to hardcode a per-model constant.
                         # Single-unit devices fall through this branch and get
                         # capacity_wh from the else below.
                         "capacity_wh": _total_capacity_wh(view_sn, model_code)}
    elif telemetry and view_sn:
        telemetry = {**telemetry,
                     "capacity_wh": _total_capacity_wh(view_sn, model_code)}

    energy = None
    try:
        if view_sn and not is_home:
            today = _cached_today_totals(view_sn, account_generation=generation)
            energy = _cached_energy_totals(view_sn, account_generation=generation)
            if today is not None:
                energy = {**(energy or {}), **today}
    except Exception as e:
        log.debug("energy totals lookup failed: %s", e)

    # Shallow-copy cloud_meta so we can override selected_device_id without
    # mutating the cached state shared with all other clients.
    cloud_out = dict(state.last_cloud_meta) if state.last_cloud_meta else None
    if cloud_out is not None:
        cloud_out["selected_device_id"] = view_id

    # Enabled devices expose their watchdog state; disabled devices send
    # null so the UI clears any stale AC-button decoration.
    watchdog_state = None
    if view_sn and _inverter_watchdog_enabled(view_sn, model_code):
        watchdog_state = inverter_watchdog.state_to_dict(
            inverter_watchdog.get_state(view_sn))
    if telemetry and not is_home:
        telemetry = {**telemetry, "grid_w": _grid_w(telemetry, view_sn)}
    result = {
        "connection_status": state.connection_status,
        "connection_error": state.connection_error,
        "data_stuck": None,
        "device": device_info,
        "last_update_ts": state.last_update_ts,
        "telemetry": telemetry,
        # Piggy-back packs on the WS broadcast so per-pack rows update at
        # the same cadence as the SOC card. Empty list for devices without
        # packs (e.g. HomePower 3000) — UI hides the card on empty.
        "battery_packs": view_packs,
        "battery_packs_meta": _pack_metadata(view_sn or "", time.time()),
        "history": history,
        "mock_mode": state.backend == "mock",
        "backend": state.backend,
        "low_battery_threshold": user_settings.get("low_battery_threshold"),
        "source": state.last_source,
        "cloud": cloud_out,
        "energy": energy,
        "inverter_watchdog": watchdog_state,
    }
    stuck = _shown_stuck(view_sn) if telemetry else None
    if stuck is None and telemetry and telemetry.get("measurement_suspect"):
        stuck = {"since": None, "last_real_ts": None}
    if stuck:
        result.update(connection_status="error", connection_error=_data_stuck_text(stuck),
                      data_stuck=stuck)
    # A worker may have waited on history while the cloud account changed.
    # Never combine the previous account's readings with new Home metadata.
    # The next live tick will populate the new account's complete snapshot.
    if generation != state.account_generation:
        result.update(
            device=None, telemetry=None, history=[], energy=None,
            battery_packs=[], battery_packs_meta=None, cloud=None,
            inverter_watchdog=None, source=None, last_update_ts=None, data_stuck=None,
            connection_status=state.connection_status,
            connection_error=state.connection_error,
        )
    return result


# ---------- FastAPI ----------
def _find_sun_phases(forecast_hours: list[dict]) -> tuple[int | None, int | None, dict, dict]:
    """Walk a forecast and return (sunset_ts, sunrise_ts, sunset_entry,
    sunrise_entry). Sunset = last hour with solar_w > 0 before a dark run.
    Sunrise = first hour with solar_w > 0 after a dark run. Either may be
    None if not found within the forecast window."""
    sunset_ts: int | None = None
    sunrise_ts: int | None = None
    sunset_entry: dict = {}
    sunrise_entry: dict = {}
    in_day = (forecast_hours[0].get("solar_w") or 0) > 0 if forecast_hours else False
    for i, h in enumerate(forecast_hours):
        sun = (h.get("solar_w") or 0) > 0
        if in_day and not sun:
            # transition day → night: previous hour was sunset
            if i > 0:
                sunset_ts = int(forecast_hours[i - 1]["ts"])
                sunset_entry = forecast_hours[i - 1]
        if not in_day and sun:
            # transition night → day: previous hour was the last dark hour
            # (i.e., sunrise's predicted SOC)
            if i > 0 and sunrise_ts is None:
                sunrise_ts = int(forecast_hours[i - 1]["ts"])
                sunrise_entry = forecast_hours[i - 1]
                break
        in_day = sun
    return sunset_ts, sunrise_ts, sunset_entry, sunrise_entry


def _local_date_str(ts: int, tz_offset_seconds: int) -> str:
    """ISO YYYY-MM-DD in the user's local TZ."""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(
        ts + tz_offset_seconds, tz=timezone.utc
    ).strftime("%Y-%m-%d")


async def _update_daily_summary(device_sn: str, fcast: dict,
                                tz_offset_seconds: int) -> None:
    """Keep rolling estimates on the sunset date, including after midnight.

    The database freezes a separate sunset-to-sunrise snapshot. Both the
    smart-charge tick and the dashboard/background forecast path write here.
    """
    fc = fcast.get("forecast") or []
    if not fc:
        return
    sunset_ts, sunrise_ts, sunset_e, sunrise_e = _find_sun_phases(fc)
    now = int(time.time())
    night_date = _local_date_str(
        sunset_ts if sunset_ts is not None else
        sunrise_ts - 86400 if sunrise_ts is not None else now,
        tz_offset_seconds,
    )

    pred_sunset = sunset_e.get("predicted_soc") if sunset_e else None
    pred_sunrise = sunrise_e.get("predicted_soc") if sunrise_e else None

    main_wh, pack_wh = _capacity_hints(device_sn)
    actual_sunset = (state.energy.system_soc_at(
                         device_sn, sunset_ts,
                         main_capacity_wh=main_wh,
                         pack_capacity_wh=pack_wh)
                     if sunset_ts and sunset_ts <= now else None)
    actual_sunrise = (state.energy.system_soc_at(
                          device_sn, sunrise_ts,
                          main_capacity_wh=main_wh,
                          pack_capacity_wh=pack_wh)
                      if sunrise_ts and sunrise_ts <= now else None)

    state.energy.upsert_daily_summary(
        device_sn=device_sn, local_date=night_date,
        sunset_ts=sunset_ts, sunrise_ts=sunrise_ts,
        predicted_sunset_soc_pct=pred_sunset,
        actual_sunset_soc_pct=actual_sunset,
        predicted_sunrise_soc_pct=pred_sunrise,
        actual_sunrise_soc_pct=actual_sunrise,
    )
    try:
        state.energy.backfill_daily_actuals(
            device_sn,
            main_capacity_wh=main_wh,
            pack_capacity_wh=pack_wh,
        )
    except Exception as e:
        log.debug("daily summary backfill failed: %s", e)


# Per-pack temperature (`it`, internal °C) was historically unreliable on
# the 5000 Plus — values like 4°C at 20°C+ ambient, or 135°C next to packs
# reading 78°C. We used to strip it entirely. It's now PASSED THROUGH for
# DISPLAY ONLY: the per-pack dropdown shows each pack's reported temp so
# the user can eyeball whether a firmware update fixed reporting. It is
# NOT consumed by any logic — the drain model, forecast, and controllers
# use pack SOC (`rb`) and capacity, never temperature — and the UI flags
# any out-of-plausible-band value as untrusted (amber, with a tooltip)
# rather than treating it as real.
def _sanitize_pack_telemetry(packs: list[dict]) -> list[dict]:
    """Pass the cloud's pack list through unchanged. Retained as the
    single per-pack ingestion hook for any future field cleaning;
    per-pack temperature is intentionally NOT stripped anymore (it's
    display-only — see the note above)."""
    return packs


_unknown_models_warned: set[int] = set()


# Plausible Wh range for any "capacity-shaped" number we find. Below
# the floor it's probably a setting in some other unit (Ah, V); above
# the ceiling it's probably a counter or a timestamp leaked through.
_PROBE_WH_MIN = 500.0
_PROBE_WH_MAX = 200_000.0
# Keys whose name suggests battery capacity. Case-insensitive substring.
_PROBE_CAPACITY_KEY_RE = re.compile(
    r"capacity|battery_?wh|cell_?wh|nominal_?wh|rated_?wh", re.IGNORECASE,
)
_PROBE_KWH_KEY_RE = re.compile(r"kwh|kw_?h", re.IGNORECASE)


def _extract_capacity_candidates(probe_results: dict | None) -> list[dict]:
    """Walk a probe-endpoints response tree and find numeric values
    that look like a battery capacity. Returns a list of candidate
    dicts {endpoint, key_path, raw_value, capacity_wh, units}, sorted
    by descending plausibility (currently: prefer 5040, 2042, etc. —
    "round" Wh figures Jackery uses)."""
    if not isinstance(probe_results, dict):
        return []
    candidates: list[dict] = []

    def _walk(obj: Any, endpoint: str, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                _walk(v, endpoint, f"{path}.{k}" if path else k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _walk(v, endpoint, f"{path}[{i}]")
        elif isinstance(obj, (int, float)) and obj > 0:
            leaf = path.rsplit(".", 1)[-1].split("[")[0]
            if not _PROBE_CAPACITY_KEY_RE.search(leaf):
                return
            wh: float | None = None
            units = "wh"
            if _PROBE_KWH_KEY_RE.search(leaf) and 0.5 <= obj <= 200:
                wh = float(obj) * 1000.0
                units = "kwh"
            elif _PROBE_WH_MIN <= obj <= _PROBE_WH_MAX:
                wh = float(obj)
            if wh is not None:
                candidates.append({
                    "endpoint": endpoint,
                    "key_path": path,
                    "raw_value": obj,
                    "capacity_wh": wh,
                    "units": units,
                })

    for endpoint, response in probe_results.items():
        if isinstance(response, dict):
            _walk(response, endpoint, "")

    # De-duplicate identical (endpoint, value) pairs — the same number
    # often surfaces multiple times in nested structures.
    seen: set[tuple[str, float]] = set()
    deduped = []
    for c in candidates:
        key = (c["endpoint"], c["capacity_wh"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(c)
    return deduped


async def _auto_probe_device(device_sn: str, device_id: str,
                              model_code: int, model_name: str) -> None:
    """Background task: probe the cloud for an unknown device,
    extract capacity candidates, and stash results in state for the
    Device tab to render. Idempotent per device_sn so a re-trigger
    while a probe is in flight is a no-op."""
    if not device_sn or device_sn in state.auto_probe_in_flight:
        return
    state.auto_probe_in_flight.add(device_sn)
    try:
        rpc = getattr(state.client, "_rpc", None)
        if rpc is None:
            log.debug("auto-probe skipped: bridge RPC unavailable")
            return
        log.info("Auto-probing cloud for unknown model_code=%s "
                 "(device_sn=%s, name=%r) — looking for capacity hints…",
                 model_code, device_sn, model_name)
        try:
            result = await asyncio.wait_for(
                rpc("cloud_probe", device_id=device_id), timeout=30.0,
            )
        except (TimeoutError, Exception) as e:
            log.warning("auto-probe failed for device_sn=%s: %s", device_sn, e)
            state.auto_probe_results[device_sn] = {
                "device_sn": device_sn, "model_code": model_code,
                "model_name": model_name, "device_id": device_id,
                "ts": time.time(), "error": str(e)[:200],
                "candidates": [], "raw": {},
            }
            return
        raw = (result or {}).get("results") or {}
        candidates = _extract_capacity_candidates(raw)
        state.auto_probe_results[device_sn] = {
            "device_sn": device_sn, "model_code": model_code,
            "model_name": model_name, "device_id": device_id,
            "ts": time.time(), "error": None,
            "candidates": candidates, "raw": raw,
        }
        if candidates:
            log.info("Auto-probe found %d capacity candidate(s) for "
                     "device_sn=%s: %s", len(candidates), device_sn,
                     [(c["endpoint"], c["key_path"], c["capacity_wh"])
                      for c in candidates[:5]])
        else:
            log.info("Auto-probe found no capacity candidates for "
                     "device_sn=%s; user will need to set a per-device "
                     "override or PR models.json. Probed endpoints: %s",
                     device_sn, list(raw.keys()))
    finally:
        state.auto_probe_in_flight.discard(device_sn)


def _flag_unknown_models(cloud_meta: dict | None) -> None:
    """Loudly log devices whose model_code isn't in the catalog. Once
    per process per model_code so the warning stays useful instead of
    spamming. Also kicks off a background auto-probe of the cloud for
    capacity hints. The Device tab surfaces both in the UI."""
    if not isinstance(cloud_meta, dict):
        return
    for d in cloud_meta.get("devices") or []:
        if not isinstance(d, dict):
            continue
        if d.get("api_family") == "home" or d.get("read_only"):
            continue
        mc = d.get("model_code")
        if mc is None:
            continue
        try:
            mc_int = int(mc)
        except (TypeError, ValueError):
            continue
        if mc_int in forecaster.BATTERY_CAPACITY_WH:
            continue
        if mc_int in _unknown_models_warned:
            continue
        _unknown_models_warned.add(mc_int)
        log.warning(
            "Unknown Jackery model_code=%s (model_name=%r, name=%r, "
            "device_sn=%s); using fallback capacity %d Wh. Consider "
            "adding it to models.json — see README's 'Adding a new "
            "Jackery model' section.",
            mc_int, d.get("model_name"), d.get("name"),
            d.get("device_sn") or "?",
            forecaster.DEFAULT_BATTERY_CAPACITY_WH,
        )
        device_sn = d.get("device_sn") or ""
        device_id = d.get("device_id") or ""
        if device_sn and device_id:
            asyncio.create_task(_auto_probe_device(
                device_sn, device_id, mc_int,
                d.get("model_name") or d.get("name") or "",
            ))


# ============================================================
# Per-device parameter resolution ladder
# ============================================================
# Single entry point for "what value should we use for parameter X on
# device Y?". Walks: user override (DB) → cached fit (DB) → live fit
# → catalog/probe → default → unknown. Every call returns a dict
# {value, source, ...} so callers can render "where this came from"
# in the UI and decide whether to ask the user.
#
# Adding a new resolvable parameter:
#  1. Append to energy_db.DEVICE_PARAM_KEYS so the UI knows about it
#  2. Add a clause below for the live-fit / catalog steps
#
# The DB rows themselves are written by either the UI ("user" source)
# or by background fits ("fit" / "probe" source) so the resolver can
# always read from DB first and avoid recomputing on every call.

# Cache the freshly-fit values on a short timer so the resolver can be
# hit on every API call without re-doing the math each time.
_param_fit_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_PARAM_FIT_CACHE_TTL_S = 60.0
_charge_rate_cache: dict[tuple[int, str], tuple[float, charge_rate.ChargeRate]] = {}
_outlet_supply_cache: dict[tuple[int, str], tuple[float, charge_rate.OutletSupply]] = {}


def _resolved_capacity_wh(device_sn: str | None) -> int:
    """The total system capacity (main + N expansion packs) for this
    device, in Wh. Mirrors the `battery_capacity_wh` resolver branch
    so other fits (idle overhead, charge efficiency) compute against
    the same number the simulator uses. Without this helper, callers
    would have to repeat the user-override → catalog → packs ladder
    by hand, and easily skip a step (which we did — the fit branches
    were passing `model_code=None` to _total_capacity_wh, getting the
    3024 Wh fallback * pack_count instead of the real 30240 Wh)."""
    if not device_sn:
        return forecaster.DEFAULT_BATTERY_CAPACITY_WH
    override = state.energy.get_capacity_override(device_sn)
    if override:
        return int(override)
    d = next((x for x in state.energy.list_devices()
              if x.get("device_sn") == device_sn), None)
    mc = (d or {}).get("model_code")
    return _total_capacity_wh(device_sn, mc)


def _ac_metering_settings(device_sn: str | None) -> dict:
    """How AC input is metered and the most the outlet supplies.

    On a bypass device the supply is measured from charging history; the
    configured circuit limit stays as an upper bound on it."""
    cfg = smart_charge.get_config(device_sn)
    out = {key: cfg.get(key) for key in ("ac_input_excludes_load", "ac_supply_limit_w")}
    if out["ac_input_excludes_load"] and device_sn and not _is_home_device(device_sn):
        measured = _learned_outlet_supply(device_sn)["value"]
        if measured:
            out["ac_supply_limit_w"] = min(measured, out["ac_supply_limit_w"] or measured)
    return out


def _planning_charge_settings(device_sn: str) -> dict:
    """Charging power and supply the planner should assume, from measurements.

    With a measured outlet supply the battery gets what the home leaves of
    it, up to the most it has been seen to take; the six-minute charge rate
    alone is just that difference at one moment's home load."""
    rate = _learned_charge_rate(device_sn)["value"]
    metering = _ac_metering_settings(device_sn)
    if metering["ac_input_excludes_load"]:
        cap = _learned_outlet_supply(device_sn)["charge_cap_w"]
        if cap:
            rate = max(rate, cap)
    return {"max_charge_w": rate, **metering}


def _cached_history(device_sn: str) -> list[dict]:
    """One-shot 14d history pull, used by the resolver's live-fit
    branch. Memoized via _param_fit_cache so multiple param lookups
    in the same request don't re-query the DB.

    Passes capacity hints so `db.history()` populates `system_soc` on
    multi-pack rigs. Without them, the forecaster fits silently fall
    back to integer `battery_pct` (main pack only) with 1pp
    quantization noise, which on this device inflates the implied
    parasitic to ~400W via quantization rounding — a 2026-05-12
    regression bisected to this missing hint. Mirrors the canonical
    `state.energy.history` call in `build_forecast`."""
    key = (device_sn, "_history")
    now = time.time()
    cached = _param_fit_cache.get(key)
    if cached and now - cached[0] < _PARAM_FIT_CACHE_TTL_S:
        return cached[1]  # type: ignore[return-value]
    main_wh, pack_wh = _capacity_hints(device_sn)
    h = state.energy.history(
        device_sn, hours=14 * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
        include_calibration=True,
    )
    _param_fit_cache[key] = (now, h)
    return h


def _learned_charge_rate(device_sn: str) -> charge_rate.ChargeRate:
    now = time.time()
    cache_key = (state.account_generation, device_sn)
    cached = _charge_rate_cache.get(cache_key)
    if cached and 0 <= now - cached[0] < 60:
        return cached[1]
    try:
        history = state.energy.history(device_sn, hours=charge_rate.LOOKBACK_DAYS * 24,
                                       bucket_s=60, until_ts=int(now // 60) * 60)
        rate = charge_rate.learn_charge_rate(
            history, now_ts=now, tz_offset_seconds=device_location.get_tz_offset())
    except Exception:
        log.warning("AC charge-rate history unavailable; using default", exc_info=True)
        rate = charge_rate.learn_charge_rate([], now_ts=now)
        rate["note"] = "Charge-rate history unavailable; using 1,000 W"
    state.energy.set_device_param(device_sn, "max_charge_w", rate["value"],
                                  source=rate["source"], n_samples=rate["n_samples"],
                                  note=rate["note"])
    _charge_rate_cache[cache_key] = (now, rate)
    return rate


def _learned_outlet_supply(device_sn: str) -> charge_rate.OutletSupply:
    now = time.time()
    cache_key = (state.account_generation, device_sn)
    cached = _outlet_supply_cache.get(cache_key)
    if cached and 0 <= now - cached[0] < 600:
        return cached[1]
    try:
        history = state.energy.history(device_sn, hours=charge_rate.LOOKBACK_DAYS * 24,
                                       bucket_s=60, until_ts=int(now // 60) * 60)
        supply = charge_rate.learn_outlet_supply(history, now_ts=now)
    except Exception:
        log.warning("outlet supply history unavailable; using the configured limit", exc_info=True)
        supply = charge_rate.learn_outlet_supply([], now_ts=now)
    _outlet_supply_cache[cache_key] = (now, supply)
    return supply


def resolve_device_param(device_sn: str, key: str) -> dict[str, Any]:
    """Walk the resolution ladder for `key` on `device_sn`. Returns a
    dict with at least {value, source}; may also include n_samples,
    confidence, note, updated_at when those make sense.

    Source values, in priority order:
      'user'    — user-set override in DB (Device tab form, etc.)
      'fit'     — cached fit from DB (auto-fit results, persisted)
      'probe'   — cloud-probe result (e.g. discovered capacity)
      'catalog' — bundled lookup (models.json for capacity)
      'default' — population fallback (cold-start)
      'unknown' — none of the above; UI should ask the user

    The resolver writes back fresh fits to DB (source='fit') so a
    subsequent call returns the cached value without recomputing.
    """
    if not device_sn or not key:
        return {"value": None, "source": "unknown"}

    if _is_home_device(device_sn):
        value = _total_capacity_wh(device_sn) if key == "battery_capacity_wh" else None
        return {"value": value, "source": "home-cloud" if value is not None else "unavailable",
                "note": "Home system total; portable model fitting unavailable"}

    if key == "max_charge_w":
        return {**_learned_charge_rate(device_sn), "read_only": True}

    # Step 1: anything stored in DB wins (user overrides + cached fits).
    stored = state.energy.get_device_param(device_sn, key)
    if stored and stored.get("value") is not None:
        if stored.get("source") == "user":
            return {**stored, "source": "user"}
        # Source-of-truth is always the live re-resolution: fits are
        # sub-millisecond once `_cached_history` memoizes the 14d
        # window for the request, and probes are bounded. The DB row
        # is a record of the latest result for UI staleness display
        # and historical analysis, NOT a cache that shadows the
        # current fit. Earlier we cached 'fit'/'probe' results for
        # 24h, which had the awful side effect of locking in buggy
        # values across deploys. Now, only `source='user'` returns
        # early — every other key re-runs the ladder.

    # Step 2: live computation per parameter.
    if key == "battery_capacity_wh":
        # Return the SYSTEM-wide capacity (main + N expansion packs),
        # not just the per-unit catalog value — that's what the
        # simulator actually uses. Source priority: user override
        # (capacity_wh_override) > catalog * packs > default.
        try:
            override = state.energy.get_capacity_override(device_sn)
            if override:
                state.energy.set_device_param(
                    device_sn, key, float(override), source="user",
                    note="capacity_wh_override",
                )
                return {"value": float(override), "source": "user",
                        "updated_at": int(time.time())}
            d = next((x for x in state.energy.list_devices()
                      if x.get("device_sn") == device_sn), None)
            mc = (d or {}).get("model_code")
            total = _total_capacity_wh(device_sn, mc)
            source = "catalog" if mc in forecaster.BATTERY_CAPACITY_WH else "default"
            n_packs = len(state.battery_packs_by_sn.get(device_sn, []))
            state.energy.set_device_param(
                device_sn, key, float(total), source=source,
                note=f"main + {n_packs} pack(s)" if n_packs else "main only",
            )
            return {"value": float(total), "source": source,
                    "note": f"main + {n_packs} pack(s)" if n_packs else "main only",
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s catalog failed: %s", device_sn, key, e)

    elif key == "inverter_overhead_pct":
        try:
            cap = _resolved_capacity_wh(device_sn)
            # Use the joint drain-model fit so the percentage and the
            # parasitic baseline come from the same regression — the
            # standalone percentage fit systematically overestimates
            # overhead on devices with significant constant draw.
            _parasitic_w, pct, n = forecaster.fit_drain_model(
                _cached_history(device_sn), cap,
                pack_count=_pack_count_for(device_sn),
            )
            source = "fit" if n >= 5 else "default"
            state.energy.set_device_param(
                device_sn, key, pct, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 10 else "low"),
            )
            return {"value": pct, "source": source, "n_samples": n,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    elif key == "parasitic_w":
        try:
            cap = _resolved_capacity_wh(device_sn)
            parasitic, _pct, n = forecaster.fit_drain_model(
                _cached_history(device_sn), cap,
                pack_count=_pack_count_for(device_sn),
            )
            source = "fit" if n >= 5 else "default"
            state.energy.set_device_param(
                device_sn, key, parasitic, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 10 else "low"),
            )
            return {"value": parasitic, "source": source, "n_samples": n,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    elif key == "charge_efficiency":
        try:
            cap = _resolved_capacity_wh(device_sn)
            v, n = forecaster.fit_charge_efficiency(
                _cached_history(device_sn), cap,
                ac_input_excludes_load=_ac_metering_settings(device_sn)["ac_input_excludes_load"])
            source = "fit" if n >= 5 else "default"
            state.energy.set_device_param(
                device_sn, key, v, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 10 else "low"),
            )
            return {"value": v, "source": source, "n_samples": n,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    elif key == "solar_coefficient":
        try:
            ehist = _cached_history(device_sn)
            # The solar fit needs paired weather + energy samples; we
            # only have weather observations stored locally. Query the
            # last 14d.
            wx = state.energy.list_weather_observations(
                since_ts=int(time.time()) - 14 * 86400, limit=14 * 24,
            )
            # Show what the forecast uses: the response to direct sun and
            # the worth of diffuse light when the split model has enough
            # history, the single GHI coefficient otherwise.
            split = forecaster.fit_solar_split(ehist, wx)
            if split:
                k_val, ratio, n = split
                source = "fit"
                note = (f"Watts per W/m² of direct sun. Diffuse light under cloud "
                        f"counts for {round(ratio * 100)}% of that.")
            else:
                k_val, n = forecaster.fit_solar_coefficient(ehist, wx)
                source = "fit" if n >= forecaster.MIN_FIT_SAMPLES else "default"
                note = None
            state.energy.set_device_param(
                device_sn, key, k_val, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 5 else "low"),
                note=note,
            )
            return {"value": k_val, "source": source, "n_samples": n, "note": note,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    # Last resort: a fit raised an exception or returned None but we
    # have a previously-stored value — better than telling the caller
    # "unknown" when we have history.
    if stored and stored.get("value") is not None:
        return {**stored, "source": stored.get("source") or "unknown"}

    # Nothing available — caller surfaces "ask user" UI.
    return {"value": None, "source": "unknown"}


def _smart_charge_floor_pct(device_sn: str | None) -> float | None:
    """Always returns None — the displayed/persisted prediction is now
    the unclamped truth, regardless of smart-charge mode.

    Background: an earlier iteration applied a floor in the simulator
    matching `target_sunrise_soc_pct` so that long-lead predictions
    didn't saturate at 0% (the controller would grid-charge in active
    mode, holding SOC at target). The user pushed back 2026-05-06: the
    prediction should show the TRUTH — what the battery will actually
    do without intervention. The controller's intervention is a separate
    concept, surfaced via the smart-charge plan (predicted vs target +
    deficit + charge schedule). Conflating them was a feedback loop
    where the forecast lied to make the controller's behavior look
    prettier, and it hid real model bias from the AI advisor (anomaly
    2026-05-06T03:42 explicitly recommended exposing the unclamped
    forecast).

    The function is kept (returning None) rather than ripped out so the
    git blame / rollback path is obvious. compute_plan still computes a
    deficit against the baseline; with floor=None for everyone, the
    `forecast` and `baseline_forecast` arguments to compute_plan are
    identical, which the deficit math handles correctly."""
    return None


LOAD_HISTORY_DAYS = 56
_load_history_cache: dict[str, tuple[int, list[dict]]] = {}


def _load_history(device_sn: str, now: float) -> list[dict]:
    """Eight weeks of hourly home use for the forecaster's home-use model.

    Only completed hours matter, so one read serves every forecast made
    within the same clock hour."""
    hour = int(now // 3600)
    cached = _load_history_cache.get(device_sn)
    if cached and cached[0] == hour:
        return cached[1]
    rows = state.energy.history(device_sn, hours=LOAD_HISTORY_DAYS * 24, bucket_s=3600,
                                until_ts=hour * 3600)
    _load_history_cache[device_sn] = (hour, rows)
    return rows


def _car_load_w(device_sn: str | None) -> float:
    """Configured EV-charger draw for the solar-charge plug.

    Passed to `forecaster.build_forecast` so historical solar-charge
    diversion is netted out of the learned load profile (via the
    controller's plug-state log) instead of being mis-learned as
    household demand — which inflated the weekend profile ~2-3x and
    drove the forecast to predict 0% SOC on sunny days."""
    try:
        return float(solar_charge.get_config(device_sn).get("car_load_w") or 1400)
    except Exception:
        return 1400.0


def _smart_charge_inputs(device_sn: str, now: float) -> tuple[dict, str | None]:
    """Capture one coherent, validated battery snapshot after async input fetches."""
    cloud = state.last_cloud_meta or {}
    active = state.device if state.device and state.device.device_sn == device_sn else None
    meta = next((d for d in cloud.get("devices") or []
                 if str(d.get("device_sn")) == device_sn), {})
    def known_model(value):
        return (isinstance(value, int) and not isinstance(value, bool)
                and value in forecaster.BATTERY_CAPACITY_WH)

    model = next((m for m in (getattr(active, "model_code", None), meta.get("model_code"))
                  if known_model(m)), None)
    if model is None:
        saved = next((d for d in state.energy.list_devices()
                      if d.get("device_sn") == device_sn), {})
        model = saved.get("model_code")
    entry = (cloud.get("devices_telemetry") or {}).get(device_sn) or {}
    telemetry = entry.get("telemetry") or (state.last_status if active else None) or {}

    def soc(value):
        return (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
                and isfinite(value) and 0 <= value <= 100 else None)

    def fresh(received):
        return (isinstance(received, (int, float)) and not isinstance(received, bool)
                and isfinite(received) and received > 0 and -5 <= now - received <= PACK_CACHE_TTL_S)

    def receipt(received):
        return (float(received) if isinstance(received, (int, float))
                and not isinstance(received, bool) and isfinite(received) and received > 0 else None)

    def source(value):
        return value if value in ("mqtt", "http", "ble", "mock") else None

    main_soc = soc(telemetry.get("battery_percent"))
    main_received = telemetry.get("soc_source_ts")
    packs = state.battery_packs_by_sn.get(device_sn) or []
    pack_meta = state.battery_pack_meta_by_sn.get(device_sn) or {}
    pack_received = pack_meta.get("fetched_at")
    inputs = {
        "captured_at": now, "model_code": model,
        "main_soc_pct": main_soc,
        "main_soc_source_ts": receipt(main_received),
        "main_soc_source": source(telemetry.get("soc_source")),
        "pack_count": len(packs), "pack_soc_pct": [soc(p.get("rb")) for p in packs],
        "pack_sns": [str(p.get("deviceSn") or "") for p in packs],
        "pack_source_ts": receipt(pack_received),
        "pack_source": source(pack_meta.get("source")),
        "capacity_wh": None, "system_soc_pct": None,
    }
    if telemetry.get("measurement_suspect") or _measurement_suspect(device_sn):
        return inputs, "awaiting live SOC: frozen cloud measurements detected"
    if not known_model(model):
        inputs["model_code"] = None
        return inputs, "awaiting known device model and capacity"
    if main_soc is None or not fresh(main_received):
        return inputs, "awaiting valid, fresh main SOC"
    if pack_meta.get("stale") or pack_meta.get("error") or not fresh(pack_received):
        return inputs, "awaiting fresh expansion-pack state"
    if any(value is None for value in inputs["pack_soc_pct"]):
        return inputs, "awaiting valid expansion-pack SOC"
    if not packs and state.energy.latest_battery_packs(device_sn):
        return inputs, "awaiting known expansion-pack state"
    inputs["capacity_wh"] = _total_capacity_wh(device_sn, model)
    inputs["system_soc_pct"] = _system_soc_pct(main_soc, device_sn, model)
    inputs["main_capacity_wh"] = forecaster.battery_capacity_wh(model)
    inputs["pack_capacity_wh"] = forecaster.expansion_pack_capacity_wh(model)
    return inputs, None


def _smart_charge_input_snapshot(inputs: dict, cfg: dict, cost_plan: dict,
                                 weather: dict, forecast: dict, plan) -> dict:
    """Keep bounded planning inputs, excluding credentials and location coordinates."""
    end = min(plan.sunrise_ts or plan.decided_at + 36 * 3600,
              plan.decided_at + 36 * 3600) + 3600
    start = plan.decided_at // 3600 * 3600
    weather_keys = ("ts", "ghi_w_m2", "cloud_cover_pct", "direct_w_m2", "diffuse_w_m2")
    forecast_keys = ("ts", "duration_h", "solar_w", "load_w", "predicted_soc", "net_w",
                     "output_w", "ac_battery_charge_w", "ac_wall_input_w", "ac_bypass_active",
                     "load_without_baseline_w", "drain_baseline_prior_w",
                     "drain_baseline_applied_w", "load_nowcast_applied", "nowcast_split",
                     "model_correction_w")
    model_keys = ("solar_coefficient", "solar_model", "solar_diffuse_ratio", "fit_samples", "diurnal_shape", "solar_intraday_calibration",
                  "charge_efficiency",
                  "ac_input_excludes_load", "ac_supply_limit_w",
                  "charge_efficiency_source", "parasitic_w", "effective_parasitic_w", "night_standby_w", "model_correction", "home_use",
                  "pack_baseline_w", "inverter_overhead_pct", "inverter_overhead_source",
                  "solar_cap_w", "charge_ceiling_pct", "readiness", "drain_calibration",
                  "pack_baseline_applied_w", "load_nowcast")
    return {
        "version": 1, **inputs,
        "config": {k: cfg.get(k) for k in ("mode", "kasa_device_host", "target_sunrise_soc_pct", "reserve_soc_pct",
                                           "max_charge_w", "max_on_duration_minutes",
                                           "ac_input_excludes_load", "ac_supply_limit_w")},
        "cost_plan": {"type": cost_plan.get("type"), "rate_per_kwh": cost_plan.get("rate_per_kwh"),
                      "tou_rates": [{k: rate.get(k) for k in ("start_hour", "end_hour", "rate", "months")
                                    if k in rate} for rate in cost_plan.get("tou_rates") or []]},
        "weather": {"fetched_at": weather.get("fetched_at"), "model": weather.get("model"),
                    "stale": bool(weather.get("stale")),
                    "utc_offset_seconds": weather.get("utc_offset_seconds"),
                    "hourly": [{k: h.get(k) for k in weather_keys}
                               for h in weather.get("hourly") or [] if start <= h["ts"] <= end]},
        "model": {k: forecast.get(k) for k in model_keys if k in forecast},
        "baseline_forecast": [{k: h.get(k) for k in forecast_keys if k in h}
                              for h in forecast.get("forecast") or [] if start <= h["ts"] <= end],
        "planned_hours": plan.planned_hours, "extension_active": plan.extension_active,
        "planned_intervals": plan.planned_intervals,
        "schedule_projection": {key: getattr(plan, key) for key in (
            "scheduled_sunrise_soc_pct", "scheduled_min_soc_pct", "scheduled_trajectory", "reserve_soc_pct",
            "plan_feasible", "warnings", "trajectory_validated", "remaining_charge_seconds", "retained_charge_until_ts", "schedule_policy")},
        "lg_protection": plan.lg_protection,
    }


def _smart_charge_elapsed_on_seconds(device_sn: str, *, since: float, until: float) -> float:
    with state.energy._conn() as connection:
        previous = connection.execute(
            """SELECT decided_at, mode, action, executed FROM smart_charge_decisions
               WHERE device_sn=? AND decided_at<? AND mode='active' AND executed=1
                 AND action IN ('on','off') ORDER BY decided_at DESC LIMIT 1""",
            (device_sn, since)).fetchall()
        current = connection.execute(
            """SELECT decided_at, mode, action, executed FROM smart_charge_decisions
               WHERE device_sn=? AND decided_at>=? AND decided_at<=?
                 AND mode='active' AND executed=1 AND action IN ('on','off')
               ORDER BY decided_at""", (device_sn, since, until)).fetchall()
    return smart_charge.commanded_on_seconds([dict(row) for row in [*previous, *current]],
                                            since=since, until=until)


async def _smart_charge_verify_charging(device_sn: str, host: str | None, *, now: float,
                                        soc_pct: float | None, full_charge_run: bool = False,
                                        sun_covers_w: float | None = None) -> dict:
    """Did the open ON command actually produce AC input? Read-only.

    On a not_charging verdict the plug is re-read (status only, never
    toggled) so the warning can say whether the plug or the charger path
    failed. Logged once per ON run. `full_charge_run`: a periodic full
    charge holds the plug on (no AC input is expected while the sun covers
    what the battery takes: near the top, or with the panels at
    `sun_covers_w`, the stored charging power, or more; see charge_verify)."""
    import charge_verify

    with state.energy._conn() as connection:
        decisions = connection.execute(
            """SELECT decided_at, mode, action, executed FROM smart_charge_decisions
               WHERE device_sn=? AND decided_at>=? AND decided_at<=?
                 AND mode='active' AND executed=1 AND action IN ('on','off')
               ORDER BY decided_at""", (device_sn, now - 86400, now)).fetchall()
        on_since = charge_verify.commanded_on_since([dict(row) for row in decisions])
        buckets = [] if on_since is None else [dict(row) for row in connection.execute(
            """SELECT bucket, ac_input_wh, last_ac_input_w, last_solar_w, last_source_ts FROM samples
               WHERE device_sn=? AND bucket>=? ORDER BY bucket""",
            (device_sn, int(on_since // 60 * 60)))]
    verdict = charge_verify.assess(on_since=on_since, now=now, buckets=buckets, soc_pct=soc_pct,
                                   full_charge_run=full_charge_run, sun_covers_w=sun_covers_w)
    if verdict["status"] != "not_charging":
        return verdict
    plug_is_on = None
    if host:
        try:
            plug_is_on = (await kasa_client.status(host)).get("is_on")
        except Exception as error:
            verdict["plug_error"] = str(error)
    verdict["plug_is_on"] = plug_is_on
    verdict["warning"] = charge_verify.warning_text(verdict, plug_is_on)
    logged = state.__dict__.setdefault("smart_charge_not_charging_logged", {})
    if logged.get(device_sn) != on_since:
        logged[device_sn] = on_since
        log.warning("smart_charge %s: commanded ON since %s but no AC input for %.0f min "
                    "(plug %s reports is_on=%s)", device_sn,
                    time.strftime("%H:%M:%SZ", time.gmtime(on_since)),
                    verdict["minutes_without_ac"], host, plug_is_on)
    return verdict


def _smart_charge_committed_until(device_sn: str, *, now: float, sunrise: float | None,
                                  config: dict, capacity_wh: int) -> int | None:
    """Recover only the still-active interval of a recent validated ON command."""
    from smart_charge_schedule import SCHEDULE_POLICY

    if not sunrise or config.get("mode") != "active" or not config.get("kasa_device_host"):
        return None
    with state.energy._conn() as connection:
        row = connection.execute(
            """SELECT decided_at, action, sunrise_ts, input_snapshot_json
               FROM smart_charge_decisions WHERE device_sn=? AND decided_at>=? AND decided_at<=?
               AND mode='active' AND executed=1 AND action IN ('on','off')
               ORDER BY decided_at DESC LIMIT 1""", (device_sn, now - 600, now)).fetchone()
    if (not row or row["action"] != "on" or row["sunrise_ts"] != sunrise
            or not 0 <= now - row["decided_at"] <= 600):
        return None
    try:
        snapshot = json.loads(row["input_snapshot_json"] or "null")
    except (TypeError, ValueError):
        return None
    if (not isinstance(snapshot, dict) or snapshot.get("version") != 1
            or snapshot.get("capacity_wh") != capacity_wh
            or not isinstance(snapshot.get("schedule_projection"), dict)
            or snapshot["schedule_projection"].get("trajectory_validated") is not True
            or snapshot["schedule_projection"].get("schedule_policy") != SCHEDULE_POLICY):
        return None
    if (snapshot.get("full_charge") or {}).get("state") == "charging":
        return None             # a full charge's run is not a planner interval to carry on
    previous_config = snapshot.get("config")
    if not isinstance(previous_config, dict) or any(
            previous_config.get(key) != config.get(key) for key in (
                "mode", "kasa_device_host", "target_sunrise_soc_pct", "reserve_soc_pct",
                "max_on_duration_minutes", "ac_input_excludes_load", "ac_supply_limit_w")):
        return None
    intervals = snapshot.get("planned_intervals")
    if not isinstance(intervals, list) or len(intervals) > 72:
        return None
    for interval in intervals:
        if not isinstance(interval, dict):
            continue
        start, end = interval.get("start"), interval.get("end")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
               for value in (start, end)):
            continue
        if start <= row["decided_at"] <= now < end <= sunrise and 0 < end - start <= 3600:
            return int(end)
    return None


# How far back the latest executed plug command still counts as the plug's
# state. Ticks are about five minutes apart, so two of them span just over 600
# seconds: with a 600-second look-back, a single tick that executed nothing
# (stale telemetry, a failed plug command) made the next one forget the charge
# in progress and plan it afresh, which can switch the plug off for a few
# minutes. It happened twice during a charge in November 2026.
SMART_CHARGE_RUN_LOOKBACK_S = 1200


def _smart_charge_min_block_until(device_sn: str, *, now: float, sunrise: float | None,
                                  config: dict) -> int | None:
    """End of the minimum charge block for the ON run still in progress.

    Only a run whose latest executed command is a fresh ON for this sunrise
    cycle qualifies. The schedule decides whether to honour it (cheapest
    tariff tier, no hold, budget left, target not already covered)."""
    from smart_charge_schedule import MIN_CHARGE_BLOCK_S

    if not sunrise or config.get("mode") != "active" or not config.get("kasa_device_host"):
        return None
    executed = ("FROM smart_charge_decisions WHERE device_sn=? AND decided_at>=? AND decided_at<=? "
                "AND mode='active' AND executed=1 AND action")
    with state.energy._conn() as connection:
        latest = connection.execute(
            f"SELECT decided_at, action, sunrise_ts {executed} IN ('on','off') "
            "ORDER BY decided_at DESC LIMIT 1",
            (device_sn, now - SMART_CHARGE_RUN_LOOKBACK_S, now)).fetchone()
        if not latest or latest["action"] != "on" or latest["sunrise_ts"] != sunrise:
            return None
        last_off = connection.execute(
            f"SELECT MAX(decided_at) {executed}='off'", (device_sn, now - 86400, now)).fetchone()[0]
        on_since = connection.execute(
            f"SELECT MIN(decided_at) {executed}='on'",
            (device_sn, max(now - 86400, (last_off or 0) + 1), now)).fetchone()[0]
    if on_since is None:
        return None
    until = int(min(on_since + MIN_CHARGE_BLOCK_S, sunrise))
    return until if until > now else None


def _smart_charge_run_active(device_sn: str, *, now: float, sunrise: float | None,
                             config: dict) -> bool:
    """Whether the latest executed command, for this sunrise cycle, left the plug on."""
    if not sunrise or config.get("mode") != "active" or not config.get("kasa_device_host"):
        return False
    with state.energy._conn() as connection:
        latest = connection.execute(
            """SELECT action, sunrise_ts FROM smart_charge_decisions
               WHERE device_sn=? AND decided_at>=? AND decided_at<=?
               AND mode='active' AND executed=1 AND action IN ('on','off')
               ORDER BY decided_at DESC LIMIT 1""",
            (device_sn, now - SMART_CHARGE_RUN_LOOKBACK_S, now)).fetchone()
    return bool(latest and latest["action"] == "on" and latest["sunrise_ts"] == sunrise)


# ---------- Periodic full charge (full_charge.py) ----------
# Full charges found in history, per device: read once over LOOKBACK_DAYS,
# then only the newest rows (re-reading FULL_CHARGE_RESCAN_S so a pack
# reading stored late, or the 20-minute BMS rule, still counts, and from the
# charger's last draw in grid charging still on: full_charge.open_draw_ts).
FULL_CHARGE_SCAN_TTL_S = 60
FULL_CHARGE_RESCAN_S = 2 * 3600
_FULL_CHARGE_SCAN: dict[str, dict] = {}
# One history scan at a time (the first after a restart reads up to
# LOOKBACK_DAYS); the event loop's callers run that first one in a worker
# thread (_full_charge_warm).
_FULL_CHARGE_SCAN_LOCK = threading.Lock()
_NO_FULL_HISTORY: dict = {"episodes": [], "last_full_ts": None}
# The latest full_charge.decide result per device (made with the forecast on
# each recorded smart-charge tick, with `planned_at`); the cheaper status
# reuses its state while it is fresh.
_FULL_CHARGE_PLANNED: dict[str, dict] = {}
# Measured BMS top-off allowance per full charge (episode start -> hours or None).
_FULL_CHARGE_TOP_OFF: dict[tuple[str, int], float | None] = {}
# One grid-plug command at a time per device: a planner tick's command and
# the OFF a settings change sends as smart charge leaves active mode
# (_full_charge_left_active) take this lock in turn.
_SMART_CHARGE_PLUG_LOCKS: dict[str, asyncio.Lock] = {}
# The second the last recorded tick that took that lock is stamped with (its
# decision row may be written after the settings change's OFF row: Claude's
# narration comes in between). That OFF is stamped after it, so it sorts last.
_SMART_CHARGE_PLUG_TICK_AT: dict[str, int] = {}


def _smart_charge_plug_lock(device_sn: str) -> asyncio.Lock:
    return _SMART_CHARGE_PLUG_LOCKS.setdefault(device_sn, asyncio.Lock())


def _full_charge_tz(now: float):
    """The device's time zone for calendar months (daylight saving included)."""
    from zoneinfo import ZoneInfo

    name = device_location.get_timezone_name()
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return full_charge.fixed_zone(device_location.get_tz_offset(now))


def _wake_smart_charge() -> None:
    """Plan now rather than at the next tick, from any thread: asyncio.Event
    is not thread-safe, so a worker thread hands the set to the event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        loop = getattr(state, "loop", None)
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(state.smart_charge_wake.set)
        return
    state.smart_charge_wake.set()


def _full_charge_history(device_sn: str, now: float) -> dict:
    """{"episodes": [(first, last full moment)...], "last_full_ts"} from history."""
    cached = _FULL_CHARGE_SCAN.get(device_sn)
    if cached and 0 <= now - cached["checked_at"] < FULL_CHARGE_SCAN_TTL_S:
        return cached
    with _FULL_CHARGE_SCAN_LOCK:
        cached = _FULL_CHARGE_SCAN.get(device_sn)
        if cached and 0 <= now - cached["checked_at"] < FULL_CHARGE_SCAN_TTL_S:
            return cached
        since = (cached["scanned_until"] - FULL_CHARGE_RESCAN_S if cached
                 else now - full_charge.LOOKBACK_DAYS * 86400)
        if cached and cached.get("draw_ts") is not None:
            # The BMS-finished rule needs the charger's draw earlier in the
            # same stretch of grid charging: read from there (a slow top-off
            # can outlast the rescan), at most a safety bound's length back.
            since = min(since, max(cached["draw_ts"], now - full_charge.MAX_RUN_S))
        evidence = state.energy.full_charge_evidence(device_sn, since, now)
        moments = full_charge.full_moments(evidence["minutes"], evidence["packs"], evidence["grid_on"])
        found = full_charge.add_moments(cached["episodes"] if cached else [], moments)[-20:]
        result = {"checked_at": now, "scanned_until": now, "episodes": found,
                  "last_full_ts": found[-1][1] if found else None,
                  "draw_ts": full_charge.open_draw_ts(evidence["minutes"], evidence["grid_on"], now)}
        _FULL_CHARGE_SCAN[device_sn] = result
    previous = cached["last_full_ts"] if cached else None
    if (result["last_full_ts"] is not None and result["last_full_ts"] != previous and cached
            and full_charge.load_state(device_sn)["run"] is not None):
        # A run in progress ends the moment the battery is full: switch the
        # plug off now rather than at the next five-minute tick.
        _wake_smart_charge()
    return result


async def _full_charge_warm(device_sn: str | None) -> None:
    """Before the event loop asks for the full-charge status: the first
    history scan after a restart reads up to LOOKBACK_DAYS, so it runs in a
    worker thread. Later scans read only the newest rows."""
    if not device_sn or device_sn in _FULL_CHARGE_SCAN:
        return
    try:
        await asyncio.to_thread(_full_charge_history, device_sn, time.time())
    except Exception as error:
        log.debug("full charge history unavailable for %s: %s", device_sn, error)


def _full_charge_grid(cfg: dict) -> bool:
    """A grid full charge can happen: smart charge active with a plug."""
    return cfg.get("mode") == "active" and bool(cfg.get("kasa_device_host"))


def _full_charge_dry_run(cfg: dict) -> bool:
    """Test mode: the full charge works out what it would do and does none
    of it (no run, no plug, no car hold)."""
    return cfg.get("mode") == "test"


def _full_charge_manual_hold(cfg: dict) -> bool:
    """The manual hold ("Hold charging now") is on: no grid charging until
    someone turns it off, which may be weeks."""
    return bool(cfg.get("lg_interlock_enabled") and cfg.get("lg_manual_hold"))


def _full_charge_car_hold_days(device_sn: str) -> int:
    """The longest car hold without a grid run: the excess-solar balance
    window's `balance_max_window_days`, 7 if unset."""
    try:
        days = int(solar_charge.get_config(device_sn).get("balance_max_window_days") or 0)
    except Exception:
        days = 0
    return days if days > 0 else full_charge.NO_GRID_CAR_HOLD_DAYS


def _full_charge_hold_ends(device_sn: str, cfg: dict, entry: dict, now: float, tz) -> float | None:
    """With no grid run possible (or the manual hold on), when the car hold
    of this due period ends: the excess-solar balance window's
    `balance_max_window_days` (7 if unset) after the period began. None
    while a grid run can happen."""
    if _full_charge_grid(cfg) and not _full_charge_manual_hold(cfg):
        return None
    return full_charge.no_grid_hold_ends_ts(
        entry["due_since"], now, cfg["full_charge_every_months"], _full_charge_car_hold_days(device_sn), tz)


def _full_charge_plug_left_on(device_sn: str, since: float, now: float) -> bool:
    """A run cut short at `since` may have left the grid plug on: the last
    executed smart-charge command is ON, and the run was cut short under
    _full_charge_car_hold_days ago (the car is never held without a limit)."""
    if not 0 <= now - since < _full_charge_car_hold_days(device_sn) * 86400:
        return False
    return _full_charge_last_command_on(device_sn, since, now)


def _full_charge_last_command_on(device_sn: str, since: float, now: float) -> bool:
    """The last executed smart-charge command up to `now` (from a day before
    `since`) is ON: as far as anything confirmed, the grid plug is on."""
    with state.energy._conn() as connection:
        row = connection.execute(
            """SELECT action FROM smart_charge_decisions
               WHERE device_sn=? AND decided_at>=? AND decided_at<=?
                 AND mode='active' AND executed=1 AND action IN ('on','off')
               ORDER BY decided_at DESC LIMIT 1""", (device_sn, since - 86400, now)).fetchone()
    return bool(row and row["action"] == "on")


def _full_charge_settle(device_sn: str, cfg: dict, history: dict, entry: dict, now: float, *,
                        tz, persist: bool) -> dict:
    """Close what history has finished: a due period that a full charge (by
    grid or sun) ended, and a run that can no longer go on (the setting or
    grid charging switched off; the planner carries on with the plug, and
    the duration budget still counts it). A run that reached full stays
    until the smart-charge tick has the plug's OFF confirmed (it holds the
    car meanwhile). Returns the updated entry."""
    last_full = history["last_full_ts"]

    def changes_for(current: dict) -> dict:
        # Worked out from the entry as stored now (under the state lock when
        # persisting): a page reading an older copy must not undo the
        # planner's `sun_wait_ts` or `due_since` written meanwhile.
        changes: dict = {}
        run = current["run"]
        if run is not None and (not cfg["full_charge_enabled"] or not _full_charge_grid(cfg)):
            changes["run"] = None
            if full_charge.gave_up(run) and not full_charge.handed_over(run):
                # It had given up and was waiting for its OFF: keep the failure.
                changes.update(failed_ts=run["failed_ts"], failed_reason=run.get("failed_reason"))
            if cfg["full_charge_enabled"]:
                # Test mode, grid charging off or no plug: nothing will send
                # the run's OFF, and its last command may have left the plug
                # on. The car waits while that is so (a week at most).
                changes["plug_left_on_ts"] = now
        # That wait ends when an OFF has executed since (or a week passed), a
        # new run holds the car itself, or the setting is off.
        left_on = changes.get("plug_left_on_ts", current["plug_left_on_ts"])
        if left_on is not None and (not cfg["full_charge_enabled"] or changes.get("run", run) is not None
                                    or not _full_charge_plug_left_on(device_sn, left_on, now)):
            changes["plug_left_on_ts"] = None
        # The OFF that ended a run as grid charging left automatic mode was
        # not confirmed: the car waits until an OFF executes (no week's
        # limit), a new run holds the car itself, or the setting is off.
        unconfirmed = current["plug_off_unconfirmed_ts"]
        if unconfirmed is not None and (not cfg["full_charge_enabled"] or changes.get("run", run) is not None
                                        or not _full_charge_last_command_on(device_sn, unconfirmed, now)):
            changes["plug_off_unconfirmed_ts"] = None
        info = full_charge.due_info(enabled=cfg["full_charge_enabled"],
                                    every_months=cfg["full_charge_every_months"],
                                    last_full_ts=last_full, failed_ts=changes.get("failed_ts", current["failed_ts"]),
                                    now=now, tz=tz)
        if info["due"] and current["due_since"] is None:
            changes.update(due_since=now, sun_wait_ts=None)
        elif not info["due"] and current["due_since"] is not None:
            if last_full is not None and last_full >= current["due_since"]:
                changes["completed_ts"] = history["episodes"][-1][0] if history["episodes"] else last_full
                log.info("full charge: %s reached 100%%", device_sn)
            changes.update(due_since=None, sun_wait_ts=None)
        return changes

    if persist:
        return full_charge.update_state(device_sn, mutate=changes_for)
    return {**entry, **changes_for(entry)}


def _full_charge_status(device_sn: str, now: float | None = None, *, persist: bool = True) -> dict:
    """Where the periodic full charge stands, without a forecast: cheap enough
    for the excess-solar tick, the pages and the alerts."""
    now = time.time() if now is None else now
    cfg = smart_charge.get_config(device_sn)
    tz = _full_charge_tz(now)
    history = _full_charge_history(device_sn, now)
    entry = _full_charge_settle(device_sn, cfg, history, full_charge.load_state(device_sn), now,
                                tz=tz, persist=persist)
    status = full_charge.standing(
        now=now, tz=tz, enabled=cfg["full_charge_enabled"],
        every_months=cfg["full_charge_every_months"], last_full_ts=history["last_full_ts"],
        failed_ts=entry["failed_ts"], run=entry["run"],
        planned=_FULL_CHARGE_PLANNED.get(device_sn), grid_available=_full_charge_grid(cfg),
        car_hold_ends_ts=_full_charge_hold_ends(device_sn, cfg, entry, now, tz),
        dry_run=_full_charge_dry_run(cfg), failed_reason=entry["failed_reason"],
        plug_left_on_until=(entry["plug_left_on_ts"] + _full_charge_car_hold_days(device_sn) * 86400
                            if entry["plug_left_on_ts"] is not None else None),
        plug_off_unconfirmed=entry["plug_off_unconfirmed_ts"] is not None)
    return {**status, "completed_ts": entry["completed_ts"],
            "failed_reason": entry["failed_reason"] if status["failed_ts"] else None}


def _full_charge_setting_on(device_sn: str | None) -> bool:
    try:
        return bool(device_sn) and smart_charge.get_config(device_sn)["full_charge_enabled"] is True
    except Exception:
        return False


def _full_charge_car_status(device_sn: str) -> dict | None:
    """The full-charge status for the car controller, None while the setting
    is off. Fails open: a status that cannot be worked out is None."""
    try:
        if not smart_charge.get_config(device_sn)["full_charge_enabled"]:
            return None
        return _full_charge_status(device_sn)
    except Exception as error:
        log.debug("full charge status unavailable for %s: %s", device_sn, error)
        return None


def _full_charge_car_hold(device_sn: str) -> dict | None:
    """The full-charge status when it holds car charging off, else None."""
    status = _full_charge_car_status(device_sn)
    return status if full_charge.holds_car(status) else None


def _full_charge_events(device_sn: str, now: float) -> list[dict]:
    """Activity rows: each full charge found, and a run that gave up; none
    while the setting is off (the pages then read as they did without it)."""
    try:
        if not device_sn or not smart_charge.get_config(device_sn)["full_charge_enabled"]:
            return []
        history = _full_charge_history(device_sn, now)
        entry = full_charge.load_state(device_sn)
    except Exception as error:
        log.debug("full charge history unavailable: %s", error)
        return []
    events = [{"ts": start, "kind": "battery_full", "title": "Battery full (100%)",
               "detail": "The battery reached a full charge, so the packs can balance."}
              for start, _ in history["episodes"][-5:]]
    if entry["failed_ts"]:
        events.append({"ts": entry["failed_ts"], "kind": "full_charge_failed",
                       "title": full_charge.failure_title(entry["failed_reason"]),
                       "detail": (entry["failed_reason"] or "")[:140]})
    return events


def _full_charge_top_off(device_sn: str, history: dict, capacity_wh: float,
                         stored_w: float) -> float:
    """BMS top-off allowance: measured on a recent grid full charge when one
    shows it, otherwise the stated constant."""
    for start, _ in reversed(history["episodes"][-3:]):
        key = (device_sn, int(start))
        if key not in _FULL_CHARGE_TOP_OFF:
            try:
                main_wh, pack_wh = _capacity_hints(device_sn)
                rows = state.energy.history(device_sn, hours=24, bucket_s=60,
                                            main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
                                            until_ts=start + 60)
                _FULL_CHARGE_TOP_OFF[key] = full_charge.top_off_allowance_h(
                    [{"ts": r["ts"], "soc": r.get("system_soc", r.get("battery_pct")),
                      "ac_input_w": r.get("ac_input_w"), "solar_w": r.get("solar_w")} for r in rows],
                    full_ts=start, capacity_wh=capacity_wh, stored_w=stored_w)
            except Exception as error:
                log.debug("full charge top-off history unavailable: %s", error)
                _FULL_CHARGE_TOP_OFF[key] = None
        if _FULL_CHARGE_TOP_OFF[key] is not None:
            return _FULL_CHARGE_TOP_OFF[key]
    return full_charge.TOP_OFF_ALLOWANCE_H


def _full_charge_pause_until(device_sn: str, now: float, config: dict) -> float | None:
    """An hour after a charge last ended, if that was under an hour ago: a new
    full charge waits so no pause is shorter than an hour.

    A charge ends at the first executed OFF after an executed ON. Every idle
    tick also records an executed OFF, so the latest OFF alone says nothing
    about when charging stopped."""
    from smart_charge_schedule import MIN_PAUSE_S

    if config.get("mode") != "active" or not config.get("kasa_device_host"):
        return None
    executed = ("FROM smart_charge_decisions WHERE device_sn=? AND decided_at>=? AND decided_at<=? "
                "AND mode='active' AND executed=1 AND action")
    with state.energy._conn() as connection:
        last_on = connection.execute(f"SELECT MAX(decided_at) {executed}='on'",
                                     (device_sn, now - 86400, now)).fetchone()[0]
        if last_on is None:
            return None
        stopped = connection.execute(f"SELECT MIN(decided_at) {executed}='off'",
                                     (device_sn, last_on, now)).fetchone()[0]
    if stopped is None or now - stopped >= MIN_PAUSE_S:
        return None
    return stopped + MIN_PAUSE_S


def _full_charge_step(device_sn: str, plan, *, cfg: dict, now: float, soc_pct: float,
                      capacity_wh: float, forecast: dict, sunrise: float | None,
                      charging_now: bool, lg_context: dict | None, record: bool) -> dict:
    """Ask full_charge.decide what to do and apply it to the plan; returns the
    decision.

    While a grid full charge runs (or is due to start now) the plug decision
    is its own: one contiguous run until the battery is full, outside the
    duration budget. Otherwise the planner's plan stands and only gains the
    full charge's interval and reason."""
    tz = _full_charge_tz(now)
    enabled = cfg["full_charge_enabled"]
    # With the setting off nothing here needs history: no scan on this tick.
    history = (_full_charge_history(device_sn, now) if enabled
               else _FULL_CHARGE_SCAN.get(device_sn) or _NO_FULL_HISTORY)
    grid = _full_charge_grid(cfg)
    entry = _full_charge_settle(device_sn, cfg, history, full_charge.load_state(device_sn), now,
                                tz=tz, persist=record)
    hours = forecast.get("forecast") or []
    bypass = cfg.get("ac_input_excludes_load") is True
    home = [float((h.get("output_w", h.get("load_w")) if bypass else h.get("load_w")) or 0)
            for h in hours if now < (h.get("ts") or 0) <= now + 86400]
    stored_w = full_charge.stored_charge_w(
        float(cfg.get("max_charge_w") or 0), float(forecast.get("charge_efficiency") or 0.9),
        bypass=bypass, supply_limit_w=cfg.get("ac_supply_limit_w") if bypass else None,
        home_w=sum(home) / len(home) if home else 0.0)
    lg = lg_context or {}
    hold = bool(lg.get("blocked_now") or lg.get("timing_uncertain")
                or (lg.get("charge_not_before_ts") or 0) > now)
    allowance = (_full_charge_top_off(device_sn, history, capacity_wh, stored_w) if enabled
                 else full_charge.TOP_OFF_ALLOWANCE_H)
    run = entry["run"] if grid else None
    packs_quiet = idle_since = None
    if enabled and run is not None and not full_charge.gave_up(run):
        packs_quiet, idle_since = _full_charge_run_watch(device_sn, run, now)
    decision = full_charge.decide(
        now=now, tz=tz, enabled=enabled,
        every_months=cfg["full_charge_every_months"], last_full_ts=history["last_full_ts"],
        failed_ts=entry["failed_ts"], run=run,
        soc_pct=soc_pct, capacity_wh=capacity_wh, stored_w=stored_w, allowance_h=allowance,
        sunrise_ts=sunrise, solar_ts=full_charge.solar_full_ts(hours, now, hold_s=allowance * 3600),
        ceiling_pct=forecast.get("charge_ceiling_pct"), grid_available=grid,
        planner_on=plan.action == "on" or charging_now,
        pause_until=_full_charge_pause_until(device_sn, now, cfg), hold=hold,
        forecast_hours=hours,
        sun_was_missed=full_charge.sun_missed(entry["sun_wait_ts"], now, allowance),
        car_hold_ends_ts=_full_charge_hold_ends(device_sn, cfg, entry, now, tz),
        planner_wants=plan.action == "on", dry_run=_full_charge_dry_run(cfg),
        packs_quiet_since=packs_quiet, charger_idle_since=idle_since, failed_reason=entry["failed_reason"])
    # What the grid stores while it charges: the charge check takes panels
    # giving at least this much as covering the battery during a run.
    decision["stored_w"] = round(stored_w, 1)
    if record:
        # "Evaluate now" (a dry run) does not replace what the pages show.
        _FULL_CHARGE_PLANNED[device_sn] = {**decision, "planned_at": now}
    if grid and record:
        entry = _full_charge_record(device_sn, decision, run, now) or entry
    if grid and record and decision["state"] == "waiting_for_sun" and decision["sun_ts"]:
        # The first sun day waited for this due period, kept (under the
        # state lock) so a day that passes without a full charge counts.
        sun = decision["sun_ts"]
        entry = full_charge.update_state(
            device_sn, mutate=lambda current: {} if current["sun_wait_ts"] is not None else {"sun_wait_ts": sun})
    status = full_charge.public({**decision, "completed_ts": entry["completed_ts"]})
    plan.full_charge = status
    if decision["action"] == "on":
        started = float(decision["starts_ts"] or now)
        end = int(max(started + (decision["estimate_h"] or 0) * 3600, now + 3600))
        rate = stored_w / capacity_wh * 100 if capacity_wh else 0.0
        until = sunrise if sunrise and sunrise > now else now + 36 * 3600
        path = [{"ts": int(h["ts"]), "soc": round(min(100.0, soc_pct + rate * (h["ts"] - now) / 3600), 1)}
                for h in hours if now < (h.get("ts") or 0) <= until]
        plan.action, plan.reason = "on", decision["reason"]
        plan.planned_intervals = [{"start": int(now), "end": end}]
        plan.planned_hours = list(range(int(now) // 3600 * 3600, end, 3600))
        plan.window_start, plan.window_end = int(now), end
        plan.remaining_charge_seconds = None        # the duration budget does not apply
        plan.retained_charge_until_ts = None
        plan.extension_active = False
        plan.plan_feasible, plan.warnings = True, []
        plan.scheduled_trajectory = path
        plan.scheduled_min_soc_pct = round(soc_pct, 1)
        if path:
            plan.scheduled_sunrise_soc_pct = path[-1]["soc"]
    elif decision["action"] == "off":
        plan.action, plan.reason = "off", decision["reason"]
        plan.retained_charge_until_ts = None
        plan.planned_intervals = [i for i in plan.planned_intervals or [] if i["start"] > now]
        plan.planned_hours = sorted({i["start"] // 3600 * 3600 for i in plan.planned_intervals})
    elif decision["state"] == "scheduled" and decision["starts_ts"]:
        start = int(decision["starts_ts"])
        end = int(start + (decision["estimate_h"] or 0) * 3600)
        kept = [i for i in plan.planned_intervals or [] if i["start"] < start]
        plan.planned_intervals = [*({**i, "end": min(i["end"], start)} for i in kept),
                                  {"start": start, "end": end}]
        plan.planned_hours = sorted({i["start"] // 3600 * 3600 for i in plan.planned_intervals})
        plan.window_start = plan.planned_intervals[0]["start"]
        plan.window_end = end
        plan.reason = f"{plan.reason}; {decision['reason']}"
    elif decision["enabled"] and decision["state"] in ("waiting_for_sun", "could_not_finish"):
        plan.reason = f"{plan.reason}; {decision['reason']}"
    return decision


def _full_charge_record(device_sn: str, decision: dict, run: dict | None, now: float) -> dict | None:
    """Store what a planner tick's decision did to the run; the entry as
    stored, or None when nothing changed."""
    event, after = decision["event"], decision["run"]
    started = run["started_ts"] if run else None

    def only_for_this_run(changes: dict):
        return lambda current: (changes if current["run"] is not None
                                and current["run"].get("started_ts") == started else {})

    if event == "started":
        log.info("full charge: %s started, about %.1f h", device_sn, decision["estimate_h"])
        return full_charge.update_state(device_sn, {"run": after})
    if event == "handed_over":
        # Given up while the planner wants to charge: the plug stays on as
        # one run under the planner. The attempt counts as failed now (and
        # the duration budget counts from here); the run stays, holding the
        # car, until an OFF is confirmed.
        log.warning("full charge: %s %s", device_sn, decision["reason"])
        return full_charge.update_state(device_sn, mutate=only_for_this_run({
            "run": after, "failed_ts": after["failed_ts"], "failed_reason": after["failed_reason"],
            "ended_ts": now}))
    if run is None or after == run:
        return None
    if event == "failed":
        # Given up: the run keeps the reason until its OFF is confirmed.
        log.warning("full charge: %s %s", device_sn, decision["reason"])
    # A hold began or ended (its time does not count toward the safety
    # bound), or the run is no longer due (the interval was changed: the
    # planner carries on).
    return full_charge.update_state(device_sn, {"run": after}, clear_run_started=started)


def _full_charge_run_watch(device_sn: str, run: dict, now: float) -> tuple[float | None, float | None]:
    """(packs_quiet_since, charger_idle_since) for a run that is charging:
    the last pack reading when the packs have stopped reporting (none for
    PACK_QUIET_S), and when the battery stopped taking charge since the run
    (re)started, from the minute samples. (None, None) while packs report."""
    with state.energy._conn() as connection:
        last_pack = connection.execute(
            "SELECT MAX(ts) FROM battery_packs WHERE parent_sn=? AND ts<=?", (device_sn, now)).fetchone()[0]
        if (last_pack is None or now - last_pack < full_charge.PACK_QUIET_S
                or now - last_pack > full_charge.PACK_MEMORY_S):
            return None, None
        since = max(float(run["started_ts"]), float(run.get("resumed_ts") or 0))
        rows = connection.execute(
            """SELECT bucket, last_battery_pct,
                      CASE WHEN last_input_w IS NULL AND last_ac_input_w IS NULL THEN NULL
                           ELSE MAX(COALESCE(last_input_w, 0),
                                    COALESCE(last_ac_input_w, 0) + COALESCE(last_solar_w, 0))
                      END
                 FROM samples WHERE device_sn=? AND bucket>=? AND bucket<=? ORDER BY bucket""",
            (device_sn, int(max(since, now - 12 * 3600)), int(now))).fetchall()
    if not rows or now - rows[-1][0] > 300:
        return float(last_pack), None
    return float(last_pack), full_charge.charger_idle_since([tuple(row) for row in rows], since)


def _full_charge_after_command(device_sn: str, decision: dict | None, *, action: str,
                               executed: bool, now: float) -> None:
    """A run that has ended (full, given up, or handed to the planner) is
    cleared once an OFF is confirmed: only then is the car allowed again
    (car 1.3 kW + grid charging 0.94 kW + home 0.46 kW is far above what the
    outlet supplies). A run given up records its failure then. An OFF the
    plug did not confirm stamps `off_pending_since` (the first one) on the
    run, handed-over runs included: the "Grid plug did not switch off" alert
    counts from it. An ON the plug confirmed after a hand-over (the planner
    charges again) drops that stamp: the plug is doing what it was told,
    and the alert counts from the next OFF it does not confirm."""
    run = (decision or {}).get("run")
    if not (decision and decision.get("stopping") and run):
        return
    started = run.get("started_ts")
    if action == "on":
        if executed and full_charge.off_pending_since(run) is not None:
            full_charge.update_state(device_sn, mutate=lambda current: (
                {"run": {key: value for key, value in current["run"].items() if key != "off_pending_since"}}
                if current["run"] is not None and current["run"].get("started_ts") == started
                and current["run"].get("off_pending_since") is not None else {}))
        return
    if action != "off":
        return
    if not executed:
        full_charge.update_state(device_sn, mutate=lambda current: (
            {"run": {**current["run"], "off_pending_since": now}}
            if current["run"] is not None and current["run"].get("started_ts") == started
            and current["run"].get("off_pending_since") is None else {}))
        return
    changes: dict = {"run": None}
    if decision.get("event") == "completed":
        changes["ended_ts"] = now
        log.info("full charge: %s full; grid charging off", device_sn)
    elif full_charge.gave_up(run) and not full_charge.handed_over(run):
        changes.update(failed_ts=run["failed_ts"], failed_reason=run.get("failed_reason"), ended_ts=now)
    full_charge.update_state(device_sn, mutate=lambda current: (
        changes if current["run"] is not None and current["run"].get("started_ts") == started else {}))


async def _full_charge_left_active(device_sn: str, before: dict, after: dict) -> None:
    """Smart charge has just left active mode (to test or off) while the
    full charge's own run held the grid plug: the settings change ends the
    run and sends that plug ONE OFF (nothing else would: test mode switches
    nothing). The car is free once the OFF is confirmed. If it is not, or
    there is no plug to send it to, `plug_off_unconfirmed_ts` keeps the car
    held while the last executed grid command is ON, and the "Grid plug did
    not switch off" alert counts from it. A run handed over to the planner
    is the planner's charge: it keeps the week's wait (`plug_left_on_ts`,
    see _full_charge_settle).

    It takes the plug lock in turn with the planner tick's command: a tick
    whose ON is on the wire finishes first, and this OFF follows it."""
    if before.get("mode") != "active" or after.get("mode") == "active":
        return
    async with _smart_charge_plug_lock(device_sn):
        await _full_charge_left_active_locked(device_sn, before)


async def _full_charge_left_active_locked(device_sn: str, before: dict) -> None:
    run = full_charge.load_state(device_sn)["run"]
    if run is None or full_charge.handed_over(run):
        return
    started = run.get("started_ts")
    host = before.get("kasa_device_host")
    now = time.time()
    executed = False
    if host:
        actuation: dict = {"host": host, "requested_on": False, "reported_is_on": None, "at": now}
        try:
            result = await kasa_client.set_state(host, False)
            reported = result.get("is_on") if isinstance(result, dict) else None
            actuation["reported_is_on"] = reported
            executed = reported is None or not bool(reported)
        except Exception as error:
            actuation["error"] = str(error)[:200]
        if not executed:
            log.warning("full charge: %s grid plug %s did not confirm OFF as smart charge left active mode",
                        device_sn, host)
        # After the second of the tick that held the plug before this OFF:
        # that tick's row, written later or not, sorts before it.
        decided_at = max(int(now), _SMART_CHARGE_PLUG_TICK_AT.get(device_sn, -1) + 1)
        state.energy.record_smart_charge_decision(
            device_sn, {"decided_at": decided_at, "mode": "active", "action": "off",
                        "reason": full_charge.LEFT_ACTIVE_REASON},
            executed=executed, input_snapshot={"actuation": actuation})

    def changes_for(current: dict) -> dict:
        ended = current["run"]
        if ended is None or ended.get("started_ts") != started:
            return {}
        changes = {"run": None, "ended_ts": now, "plug_left_on_ts": None,
                   "plug_off_unconfirmed_ts": (None if executed
                                               else full_charge.off_pending_since(ended) or now)}
        if full_charge.gave_up(ended):
            changes.update(failed_ts=ended["failed_ts"], failed_reason=ended.get("failed_reason"))
        return changes

    full_charge.update_state(device_sn, mutate=changes_for)
    log.info("full charge: %s ended as smart charge left active mode (grid plug OFF %s)",
             device_sn, "confirmed" if executed else "not confirmed")


def _full_charge_restart_not_before(device_sn: str, now: float, config: dict,
                                    ended_ts: float | None) -> float | None:
    """An hour after a full charge switched the plug off (at full, or giving
    up), while that is under an hour ago: the planner starts no charge
    before then, so a stop is never followed by a restart minutes later."""
    from smart_charge_schedule import MIN_PAUSE_S

    if not ended_ts or not 0 <= now - ended_ts < MIN_PAUSE_S + 1200:
        return None
    until = _full_charge_pause_until(device_sn, now, config)
    return until if until is not None and until - MIN_PAUSE_S >= ended_ts - 1 else None


async def _smart_charge_evaluate(record: bool = True,
                                 device_sn: str | None = None):
    """Pull the inputs the smart-charge module needs, compute a Plan, and
    (in active mode) toggle the configured Kasa plug. Per-device — pass
    device_sn to evaluate a specific one; defaults to the active device.
    record=False skips history + side effects."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn or not _portable_control_ready(device_sn):
        return None
    generation = state.account_generation
    cfg = smart_charge.get_config(device_sn)
    if cfg["mode"] == "off":
        return None

    # Inputs: forecast (uses the same cached weather as the Forecast tab),
    # current SOC, capacity (override-aware), TOU plan, tz offset.
    loc = device_location.get() or {}
    if not loc.get("latitude"):
        # No location → no forecast → no decision possible. Surface this in
        # the history so the user knows.
        return smart_charge.compute_plan(
            config=cfg, current_soc_pct=None,
            forecast={"forecast": []}, cost_plan=cost_module.get_plan(),
            capacity_wh=0,
        )
    lat, lon = loc["latitude"], loc["longitude"]
    weather = await weather_client.fetch_irradiance(lat, lon)
    if generation != state.account_generation or not _portable_control_ready(device_sn):
        return None
    if weather.get("error"):
        return None
    cfg = smart_charge.get_config(device_sn)
    if cfg["mode"] == "off":
        return None
    now = time.time()
    inputs, unavailable = _smart_charge_inputs(device_sn, now)
    if unavailable:
        plan = smart_charge.Plan(action="skip", reason=unavailable, mode=cfg["mode"],
                                 decided_at=int(now), current_soc_pct=inputs["system_soc_pct"],
                                 target_sunrise_soc_pct=cfg["target_sunrise_soc_pct"])
        if record:
            state.energy.record_smart_charge_decision(
                device_sn, plan.to_dict(), executed=False,
                input_snapshot={"version": 1, **inputs, "unavailable_reason": unavailable})
        return plan
    learned_rate = _learned_charge_rate(device_sn)
    cfg = {**cfg, **_planning_charge_settings(device_sn)}
    inputs["charge_rate"] = {key: value for key, value in learned_rate.items() if key != "samples"}
    inputs["outlet_supply"] = _learned_outlet_supply(device_sn)
    # If packs are attached, the forecaster needs the system-wide SOC to
    # match the system-wide capacity it'll be paired with.
    starting_soc = inputs["system_soc_pct"]
    main_wh, pack_wh = inputs["main_capacity_wh"], inputs["pack_capacity_wh"]
    energy_hist = state.energy.history(
        device_sn, hours=14 * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
        include_calibration=True,
        until_ts=now,
    )
    capacity = inputs["capacity_wh"]
    pack_count = inputs["pack_count"]
    tz_off = int(weather.get("utc_offset_seconds") or device_location.get_tz_offset() or 0)
    inputs["tz_offset_seconds"] = tz_off
    car_load_w = _car_load_w(device_sn)
    lg_context = lg_thinq.planning_context(cfg, now_ts=now)
    try:
        evidence = state.energy.planning_evidence(device_sn, now_ts=now)
    except Exception as error:
        log.warning("smart_charge recent planning evidence unavailable: %s", error)
        evidence = {"power": [], "previous_inputs": None}
    nowcast_inputs = {
        "load_history": _load_history(device_sn, now),
        "recent_power": evidence["power"],
        "load_hold_until_ts": (lg_context or {}).get("charge_not_before_ts"),
        "appliance_active": bool((lg_context or {}).get("blocked_now")),
    }
    fcast = forecaster.build_forecast(
        **nowcast_inputs,
        **_ac_metering_settings(device_sn),
        energy_history=energy_hist,
        weather_hourly=weather["hourly"],
        starting_soc_pct=starting_soc,
        capacity_wh=capacity,
        ac_charge_floor_pct=_smart_charge_floor_pct(device_sn),
        car_load_w=car_load_w,
        pack_count=pack_count,
        utc_offset_seconds=tz_off,
        now_ts=now,
    )
    # Counterfactual — same forecast computed without the AC charge
    # floor injected. Used by compute_plan to decide if AC is actually
    # needed; with the floor on, predicted_sunrise_soc is at the target
    # by construction and the deficit math collapses to zero.
    baseline_fcast = forecaster.build_forecast(
        **nowcast_inputs,
        **_ac_metering_settings(device_sn),
        energy_history=energy_hist,
        weather_hourly=weather["hourly"],
        starting_soc_pct=starting_soc,
        capacity_wh=capacity,
        ac_charge_floor_pct=None,
        car_load_w=car_load_w,
        pack_count=pack_count,
        utc_offset_seconds=tz_off,
        now_ts=now,
    )
    # If we don't have enough history yet to fit a trustworthy forecast,
    # don't act on it — return a no-op plan so the controller stays in
    # "skip" until the forecaster reports ready=True.
    if not fcast.get("ready"):
        readiness = fcast.get("readiness", {})
        return smart_charge.compute_plan(
            config=cfg, current_soc_pct=starting_soc,
            forecast={"forecast": []}, cost_plan=cost_module.get_plan(),
            capacity_wh=capacity,
            tz_offset_seconds=int(loc.get("utc_offset_seconds") or 0),
            forecast_unavailable_reason=(
                f"calibrating: {readiness.get('have_hours', 0)}h of "
                f"{readiness.get('needed_hours', 24)}h captured"
            ),
        )
    # Persist the forecast so we have a continuous trace for predicted-vs-
    # actual analytics, regardless of whether the Forecast tab is open.
    # PK collapses multiple writes within an hour so cost is bounded.
    if record:
        try:
            state.energy.record_forecast(device_sn, time.time(), fcast["forecast"])
        except Exception as e:
            log.debug("forecast persist (smart_charge) failed: %s", e)
    cost_plan = cost_module.get_plan()
    sunrise = smart_charge._find_next_sunrise(baseline_fcast.get("forecast") or [])
    try:
        # A grid full charge is outside the duration budget, and it leaves the
        # battery full: the budget counts from the end of the last one.
        full_run_ended = full_charge.load_state(device_sn)["ended_ts"] or 0
        elapsed_on_seconds = (_smart_charge_elapsed_on_seconds(
            device_sn, since=max(sunrise - 86400, full_run_ended), until=now) if sunrise else 0)
        committed_until_ts = _smart_charge_committed_until(
            device_sn, now=now, sunrise=sunrise, config=cfg, capacity_wh=capacity)
        min_block_until_ts = _smart_charge_min_block_until(
            device_sn, now=now, sunrise=sunrise, config=cfg)
        charging_now = _smart_charge_run_active(
            device_sn, now=now, sunrise=sunrise, config=cfg)
        restart_not_before = (None if charging_now else _full_charge_restart_not_before(
            device_sn, now, cfg, full_run_ended))
    except Exception as error:
        log.warning("smart_charge duration history unavailable; skipping control: %s", error)
        return smart_charge.Plan(action="skip", reason="charging duration history unavailable",
                                 mode=cfg["mode"], decided_at=int(now), plan_feasible=False,
                                 warnings=["Charging duration history unavailable; no control command sent"])
    if lg_context and lg_context["expected_finish_ts"]:
        lg_context["soc_at_finish_pct"] = lg_thinq.soc_at_finish(
            baseline_fcast, starting_soc, now_ts=now,
            finish_ts=lg_context["expected_finish_ts"])
        lg_context["soc_at_finish_basis"] = (
            "recent_metered_load_with_allowance" if baseline_fcast.get("load_nowcast")
            else "historical_load_only")
        if (baseline_fcast.get("load_nowcast")
                and baseline_fcast["load_nowcast"]["until_ts"] < lg_context["expected_finish_ts"]):
            lg_context["soc_at_finish_basis"] = "partial_recent_load_then_historical"
    plan = smart_charge.compute_plan(
        config=cfg, current_soc_pct=starting_soc,
        forecast=fcast, baseline_forecast=baseline_fcast,
        cost_plan=cost_plan,
        capacity_wh=capacity,
        tz_offset_seconds=tz_off,
        now_ts=now,
        charge_not_before_ts=max([ts for ts in ((lg_context or {}).get("charge_not_before_ts"),
                                                restart_not_before) if ts is not None], default=None),
        charging_unavailable=(lg_context or {}).get("timing_uncertain", False),
        elapsed_on_seconds=elapsed_on_seconds,
        committed_until_ts=committed_until_ts,
        min_block_until_ts=min_block_until_ts,
        charging_now=charging_now,
    )
    if plan.trajectory_validated is False:
        plan.action = "skip"
        plan.reason = "awaiting a complete, validated SOC trajectory"
    full_decision = None
    try:
        if cfg["full_charge_enabled"]:
            await _full_charge_warm(device_sn)
        full_decision = _full_charge_step(
            device_sn, plan, cfg=cfg, now=now, soc_pct=starting_soc, capacity_wh=capacity,
            forecast=baseline_fcast, sunrise=sunrise, charging_now=charging_now,
            lg_context=lg_context, record=record)
    except Exception as error:
        log.warning("full charge step failed for %s; planner decision stands: %s", device_sn, error)
    plan.lg_protection = lg_context
    plan.load_nowcast = baseline_fcast.get("load_nowcast")
    plan.energy_reconciliation = forecast_guard.reconcile_energy(
        evidence["previous_inputs"], inputs, evidence["power"],
        baseline_w=float(baseline_fcast.get("effective_parasitic_w") or 0),
        overhead_pct=float(baseline_fcast.get("inverter_overhead_pct") or 0),
    )
    inputs["energy_reconciliation"] = plan.energy_reconciliation
    # The short window's fixed allowance (~1 SOC point) hides a same-signed
    # drift of up to ~900 W on a 30 kWh rig; the same allowance over ~2h
    # exposes it. An unexplained EXTRA drop is unresolved accounting, so the
    # interval is withheld from SOC-drain learning instead of raising the
    # baseline. A negative residual (SOC fell less than modeled) usually means
    # the model is high, and is exactly what learning needs to see: warn only.
    cumulative = forecast_guard.reconcile_energy(
        evidence.get("cumulative_previous_inputs"), inputs, evidence.get("cumulative_power") or [],
        baseline_w=float(baseline_fcast.get("effective_parasitic_w") or 0),
        overhead_pct=float(baseline_fcast.get("inverter_overhead_pct") or 0),
        min_window_s=5400, max_window_s=9000,
        output_allowance_pct=0.1, baseline_allowance_w=50, max_solar_wh=20,
    )
    inputs["energy_reconciliation_cumulative"] = cumulative
    if cumulative["status"] == "discrepancy" and cumulative["unexplained_wh"] > 0 and record:
        try:
            state.energy.auto_exclude_learning_interval(
                device_sn, cumulative["start_ts"], cumulative["end_ts"],
                reason=(f"auto: cumulative SOC/power reconciliation unresolved "
                        f"({cumulative['unexplained_wh']:+.0f} Wh beyond modeled "
                        f"{cumulative['modeled_drop_wh']:.0f} Wh, tolerance "
                        f"{cumulative['tolerance_wh']:.0f} Wh); raw evidence retained"))
        except Exception as error:
            log.warning("smart_charge learning exclusion failed: %s", error)
    warnings = list(plan.warnings or [])
    reserve = cfg["reserve_soc_pct"]
    blocked = bool((lg_context or {}).get("blocked_now"))
    finish_soc = (lg_context or {}).get("soc_at_finish_pct")
    at_risk = (starting_soc <= reserve
               or (finish_soc is not None and finish_soc <= reserve)
               or (plan.scheduled_min_soc_pct is not None and plan.scheduled_min_soc_pct < reserve))
    # Held by the manual switch, not by an appliance: nothing is running, so
    # there is no appliance to pause and no finish to wait for.
    manual_hold = blocked and bool(lg_context.get("manual_hold"))
    if manual_hold and at_risk:
        warnings.append("Reserve at risk while the manual hold keeps charging OFF: "
                        "turn the manual hold off or reduce other loads.")
    elif blocked and at_risk:
        warnings.append("Reserve at risk while LG holds charging OFF: pause/defer the appliance "
                        "or reduce other loads. Charging waits for LG to confirm OFF; "
                        "the finish estimate is provisional.")
    elif starting_soc <= reserve:
        warnings.append("Battery is at or below reserve: reduce/defer large loads while charging recovers.")
    if manual_hold and not plan.load_nowcast:
        warnings.append("Recent load telemetry is unavailable; the projection during the manual hold uses "
                        "historical demand and may be optimistic. Reduce/defer loads near reserve.")
    elif blocked and not plan.load_nowcast:
        warnings.append("Recent load telemetry is unavailable; the appliance-finish SOC uses "
                        "historical demand and may be optimistic. Reduce/defer loads near reserve.")
    elif blocked and finish_soc is not None and lg_context.get("soc_at_finish_basis") == "partial_recent_load_then_historical":
        warnings.append("Appliance finish exceeds the two-hour measured-load projection; later demand "
                        "uses historical load. Recheck reserve and defer large loads if the cycle continues.")
    if (baseline_fcast.get("solar_intraday_calibration") or {}).get("reason") == "severe_site_shortfall":
        warnings.append("On-site solar is far below the weather-based model. Today's remaining solar "
                        "is reduced temporarily; check panel connections/shading and defer large loads near reserve.")
    if plan.energy_reconciliation["status"] == "discrepancy":
        residual = plan.energy_reconciliation["unexplained_wh"] / 1000
        warnings.append(f"SOC/power accounting is unresolved ({residual:+.2f} kWh beyond the modeled "
                        "energy balance). SOC and metering are not independently confirmed; "
                        "no physical loss parameter is learned from this diagnostic.")
    elif cumulative["status"] == "discrepancy":
        residual = cumulative["unexplained_wh"] / 1000
        warnings.append(f"SOC/power accounting has drifted {residual:+.2f} kWh over the last "
                        f"{(cumulative['end_ts'] - cumulative['start_ts']) / 3600:.1f} h beyond the "
                        "modeled energy balance"
                        + ("; this interval is excluded from drain learning."
                           if residual > 0 else "; the modeled drain may be too high."))
    plan.warnings = list(dict.fromkeys(warnings))
    _rescue_hold(device_sn, plan, cfg)
    if reason := lg_thinq.block_reason(cfg):
        plan.action = "off"
        plan.reason = reason
        plan.retained_charge_until_ts = None
    input_snapshot = _smart_charge_input_snapshot(inputs, cfg, cost_plan, weather, baseline_fcast, plan)
    if plan.full_charge is not None:
        input_snapshot["full_charge"] = plan.full_charge

    # Always update the daily sunset/sunrise summary regardless of mode —
    # it's pure data tracking, not a control action.
    if record:
        try:
            await _update_daily_summary(
                device_sn, fcast, int(loc.get("utc_offset_seconds") or 0))
        except Exception as e:
            log.debug("daily summary update failed: %s", e)

    if generation != state.account_generation or not _portable_control_ready(device_sn):
        return None
    executed = False
    if record and cfg["mode"] == "active" and cfg.get("kasa_device_host"):
        # Close the loop on the PREVIOUS ON command before issuing the next
        # one: an acknowledged plug toggle is not proof of charging.
        try:
            verification = await _smart_charge_verify_charging(
                device_sn, cfg.get("kasa_device_host"), now=time.time(),
                soc_pct=inputs.get("system_soc_pct"),
                full_charge_run=bool(full_decision and full_decision["action"] == "on"),
                sun_covers_w=(full_decision or {}).get("stored_w"))
        except Exception as error:
            log.warning("smart_charge charging verification failed: %s", error)
            verification = {"status": "error", "error": str(error)}
        input_snapshot["charge_verification"] = verification
        plan.charge_verification = verification
        if verification.get("warning"):
            plan.warnings = list(dict.fromkeys([*(plan.warnings or []), verification["warning"]]))
    if record:
        # One grid-plug command at a time per device: the OFF a settings change
        # sends as smart charge leaves active mode takes this lock too
        # (_full_charge_left_active), so a command on the wire finishes first.
        async with _smart_charge_plug_lock(device_sn):
            _SMART_CHARGE_PLUG_TICK_AT[device_sn] = int(plan.decided_at or now)
            # Smart charge may have left active mode while this tick worked out
            # its plan (that change switched the plug as it needed): a command
            # from here would undo it, so none is sent.
            left_active = cfg["mode"] == "active" and smart_charge.get_config(device_sn)["mode"] != "active"
            if left_active:
                log.info("smart_charge %s: left active mode during this tick; no plug command sent", device_sn)
                plan.reason = f"{plan.reason}; smart charge left automatic mode, so no plug command was sent"
            elif cfg["mode"] == "active" and plan.action in ("on", "off"):
                host = cfg.get("kasa_device_host")
                if host:
                    try:
                        result = await kasa_client.set_state(host, plan.action == "on")
                        reported = result.get("is_on") if isinstance(result, dict) else None
                        input_snapshot["actuation"] = {
                            "host": host, "requested_on": plan.action == "on",
                            "reported_is_on": reported, "at": time.time()}
                        # executed = the plug did not contradict the requested state
                        # after the command (previously: merely "no exception"; the
                        # read-back was discarded). A missing read-back stays
                        # "acknowledged". Physical charging is verified separately on
                        # the next tick (charge_verification).
                        executed = reported is None or bool(reported) == (plan.action == "on")
                        if not executed:
                            log.warning("smart_charge: plug %s reported is_on=%s after %s command",
                                        host, reported, plan.action.upper())
                            plan.warnings = list(dict.fromkeys([*(plan.warnings or []),
                                f"Charging plug did not confirm {plan.action.upper()} (reported is_on={reported})."]))
                    except lg_thinq.InterlockBlocked as error:
                        plan.action = "off"
                        plan.reason = str(error)
                        plan.retained_charge_until_ts = None
                        plan.planned_hours = []
                        plan.planned_intervals = []
                        plan.window_start = plan.window_end = None
                        plan.plan_feasible = False
                        plan.warnings = [str(error)]
                        plan.scheduled_sunrise_soc_pct = plan.baseline_predicted_sunrise_soc_pct
                        plan.scheduled_min_soc_pct = None
                        plan.lg_protection = lg_thinq.planning_context(cfg, now_ts=time.time())
                        input_snapshot["lg_protection"] = plan.lg_protection
                        input_snapshot["planned_hours"] = []
                        input_snapshot["planned_intervals"] = []
                        input_snapshot["schedule_projection"] = {key: getattr(plan, key) for key in (
                            "scheduled_sunrise_soc_pct", "scheduled_min_soc_pct", "plan_feasible", "warnings")}
                        state.smart_charge_wake.set()
                    except Exception as e:
                        log.warning("smart_charge Kasa toggle failed: %s", e)
            if not left_active:
                _full_charge_after_command(device_sn, full_decision, action=plan.action,
                                           executed=executed, now=now)

    if generation != state.account_generation or not _portable_control_ready(device_sn):
        return None
    if record:
        narration = ""
        # Belt-and-suspenders: even if the toggle is on, skip narration
        # when no usable key exists — covers the case where the user
        # cleared the key but didn't notice the toggle was still ticked.
        if cfg.get("claude_enabled"):
            try:
                import claude_narrator
                if claude_narrator.has_usable_key():
                    narration = await _smart_charge_narrate(plan)
            except Exception as e:
                log.debug("claude narration skipped: %s", e)
        # The decisions table was silently empty for weeks because we
        # were calling a non-existent smart_charge.record_decision —
        # the AttributeError got eaten by the loop's broad except. Use
        # the actual energy_db method, with the Plan converted to a dict.
        try:
            state.energy.record_smart_charge_decision(
                device_sn=device_sn,
                plan=plan.to_dict() if hasattr(plan, "to_dict") else plan,
                executed=executed,
                narration=narration,
                input_snapshot=input_snapshot,
            )
        except Exception as e:
            log.warning("smart_charge: failed to record decision: %s", e)
    return plan


async def _smart_charge_narrate(plan) -> str:
    """Optional Claude narration. Off by default — only invoked when the
    user explicitly enables it in Settings. Stub returns empty string until
    the Anthropic SDK is wired up."""
    try:
        import claude_narrator
        return await claude_narrator.narrate_smart_charge(plan)
    except Exception as e:
        log.debug("claude narration failed: %s", e)
        return ""


async def smart_charge_loop():
    """Periodic tick — every 5 minutes, run the smart-charge evaluator
    for every configured device (mode != off); LG updates wake it earlier."""
    bo = _backoff.LoopBackoff(max_s=30 * 60)
    while True:
        state.smart_charge_wake.clear()
        plans = []
        try:
            configs = smart_charge.get_all_configs()
            # Fall back to evaluating just the active device when no
            # per-device configs exist (legacy path).
            if not configs and state.device and state.device.device_sn:
                plans.append(await _smart_charge_evaluate(record=True))
            for sn, cfg in configs.items():
                if cfg.get("mode") == "off":
                    continue
                try:
                    plans.append(await _smart_charge_evaluate(record=True, device_sn=sn))
                except Exception as e:
                    log.warning("smart_charge tick failed for %s: %s", sn, e)
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.warning("smart_charge loop iteration failed: %s", e)
        try:
            delay = smart_charge.next_check_delay(plans, now=time.time(), default=bo.next_sleep(5 * 60))
            await asyncio.wait_for(state.smart_charge_wake.wait(), timeout=delay)
        except TimeoutError:
            pass


# ---------- Inverter recovery watchdog (AC-port auto-restart) ----------
# Stored in the existing per-device parameter table; an absent override
# preserves the 5000 Plus behavior and leaves every other model alone.
_INVERTER_WATCHDOG_ENABLED_KEY = "inverter_watchdog_enabled"


def _inverter_watchdog_enabled(device_sn: str, model_code: int | None) -> bool:
    if _is_home_device(device_sn):
        return False
    override = state.energy.get_device_param(
        device_sn, _INVERTER_WATCHDOG_ENABLED_KEY)
    if override is not None and override.get("value") is not None:
        return bool(override["value"])
    return model_code in inverter_watchdog.EXPLORER_5000_PLUS_MODEL_CODES


def _inverter_watchdog_device_context(device_sn: str | None) -> tuple[str, int | None]:
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device — pass device_sn explicitly")
    if state.device and state.device.device_sn == device_sn:
        return device_sn, state.device.model_code
    for device in (state.last_cloud_meta or {}).get("devices") or []:
        if str(device.get("device_sn")) == device_sn:
            return device_sn, device.get("model_code")
    raise HTTPException(404, "Jackery device not found")


# Strong refs for recovery command/cycle tasks. Separate tasks let user
# actions retract queued ON commands without cancelling the poll loop.
_WATCHDOG_CYCLE_TASKS: set = set()
_WATCHDOG_CYCLE_DEVICES: dict[asyncio.Task, str] = {}
_WATCHDOG_CYCLE_LOCK = threading.Lock()


def _forget_watchdog_cycle(task: asyncio.Task) -> None:
    with _WATCHDOG_CYCLE_LOCK:
        _WATCHDOG_CYCLE_TASKS.discard(task)
        _WATCHDOG_CYCLE_DEVICES.pop(task, None)


def _cancel_watchdog_cycles(device_sn: str) -> None:
    """Retract pending commands, including tasks awaiting the bridge lock.

    Configuration/dismiss routes run in a worker thread. Dispatch their
    cancellation to the owning loop; async output routes can cancel now.
    A command already sent to the bridge cannot be retracted.
    """
    with _WATCHDOG_CYCLE_LOCK:
        tasks = [task for task, sn in _WATCHDOG_CYCLE_DEVICES.items()
                 if sn == device_sn]
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    for task in tasks:
        loop = task.get_loop()
        if loop is current_loop:
            task.cancel()
        elif not loop.is_closed():
            loop.call_soon_threadsafe(task.cancel)

async def _inverter_watchdog_tick(device_sn: str, telemetry: dict,
                                  model_code: int | None,
                                  frame_ts: float | None = None) -> None:
    """Drive the inverter-recovery state machine for one device.

    Called from the poll_loop per-device write-sample loop, so we
    re-evaluate every cloud poll tick (default 2s). When the state
    machine says "retry", fire an AC-on MQTT command via the cloud
    client. Best-effort: any failure logs at debug and bails — the
    inverter recovery layer must never break telemetry persistence."""
    if not device_sn or not _inverter_watchdog_enabled(device_sn, model_code):
        return
    ac_on = bool(telemetry.get("ac_on"))
    out_w = telemetry.get("output_power_w")
    rs = inverter_watchdog.get_state(device_sn)
    prior_attempts = rs.consecutive_attempts
    prior_error = rs.error_message
    # Hardware-trip detection is OPT-IN: 0 disables. Operators set the
    # floor below their known 24/7 base load (this rig: house never drops
    # under ~450W, so 100W can only ever mean the inverter died).
    collapse_floor = float(
        user_settings.get("inverter_trip_recovery_min_w") or 0)
    action = inverter_watchdog.evaluate(
        rs, ac_on, float(out_w) if out_w is not None else None,
        sample_ts=frame_ts, collapse_floor_w=collapse_floor)
    # Edge-triggered logging: only log on state transitions so the
    # event log stays clean while we're idle.
    if action in ("retry", "cycle"):
        phase = ("slow" if rs.consecutive_attempts
                 > inverter_watchdog.DEFAULT_MAX_ATTEMPTS else "fast")
        setter = getattr(state.client, "set_output", None)
        if action == "cycle":
            # Hardware trip: the port claims ON with collapsed output, so
            # a plain AC-on is a no-op — toggle off, pause, on. Runs as a
            # task so the 2s pause never stalls the poll loop; the 10s
            # retry pacing prevents overlapping cycles.
            log.warning(
                "inverter_watchdog: HARDWARE TRIP for %s — port claims ON "
                "but output collapsed; cycling AC off->on (%s attempt %d)",
                device_sn, phase, rs.consecutive_attempts,
            )
            if setter:
                async def _cycle(sn=device_sn, set_fn=setter,
                                 client=state.client, recovery_state=rs,
                                 recovery_model=model_code):
                    def recovery_still_allowed():
                        if (state.client is not client
                                or inverter_watchdog.get_state(sn) is not recovery_state
                                or not _inverter_watchdog_enabled(sn, recovery_model)
                                or not recovery_state.hw_trip_active
                                or recovery_state.pending_user_off_intents):
                            return False
                        last_off = recovery_state.last_user_off_ts
                        return (not last_off or time.time() - last_off
                                >= inverter_watchdog.DEFAULT_USER_GRACE_S)

                    try:
                        if not recovery_still_allowed():
                            return
                        await set_fn("ac", False, device_sn=sn)
                        await asyncio.sleep(2.0)
                        if not recovery_still_allowed():
                            return
                        await set_fn("ac", True, device_sn=sn)
                    except Exception as e:
                        log.warning("inverter_watchdog: AC cycle failed "
                                    "for %s: %s", sn, e)
                _task = asyncio.create_task(_cycle())
                with _WATCHDOG_CYCLE_LOCK:
                    _WATCHDOG_CYCLE_TASKS.add(_task)
                    _WATCHDOG_CYCLE_DEVICES[_task] = device_sn
                _task.add_done_callback(_forget_watchdog_cycle)
        else:
            log.warning(
                "inverter_watchdog: AC=OFF for %s — sending AC-on (%s attempt %d)",
                device_sn, phase, rs.consecutive_attempts,
            )
            if setter:
                async def _retry(sn=device_sn, set_fn=setter,
                                 client=state.client, recovery_state=rs,
                                 recovery_model=model_code):
                    last_off = recovery_state.last_user_off_ts
                    if (state.client is not client
                            or inverter_watchdog.get_state(sn) is not recovery_state
                            or not _inverter_watchdog_enabled(sn, recovery_model)
                            or recovery_state.pending_user_off_intents
                            or (last_off and time.time() - last_off
                                < inverter_watchdog.DEFAULT_USER_GRACE_S)):
                        return
                    await set_fn("ac", True, device_sn=sn)

                _task = asyncio.create_task(_retry())
                with _WATCHDOG_CYCLE_LOCK:
                    _WATCHDOG_CYCLE_TASKS.add(_task)
                    _WATCHDOG_CYCLE_DEVICES[_task] = device_sn
                _task.add_done_callback(_forget_watchdog_cycle)
                try:
                    await _task
                except asyncio.CancelledError:
                    # An intentional user action cancels only this command.
                    # Cancellation of the actual poller must still propagate.
                    if asyncio.current_task().cancelling():
                        raise
                except Exception as e:
                    log.warning("inverter_watchdog: AC-on MQTT command failed "
                                "for %s: %s", device_sn, e)
    elif action == "error" and not prior_error:
        log.error(
            "inverter_watchdog: %s exhausted %d fast retries; AC still OFF — "
            "continuing slow retries every %ds until it comes back",
            device_sn, inverter_watchdog.DEFAULT_MAX_ATTEMPTS,
            int(inverter_watchdog.DEFAULT_SLOW_RETRY_INTERVAL_S),
        )
    elif action == "idle" and (prior_attempts > 0 or prior_error):
        log.info("inverter_watchdog: %s recovered (AC back ON)", device_sn)


# ---------- Solar-charge (inverse controller: Jackery → car) ----------
_PLUG_POWER_FRESH_S = 90.0           # accept cached plug_power_w up to 90s old
# Pack-balance scheduler cache: {device_sn: (checked_at, last_full_ts)}.
# The DB lookup is bounded but there's no need to run it every 30s tick;
# refresh every 5 min, and stamp completion instantly when a live main
# reading hits the target so diversion resumes without waiting a tick.
_BALANCE_LAST_FULL: dict[str, tuple[float, int | None]] = {}
_BALANCE_CACHE_TTL_S = 300.0
# When each device's currently-open balance window first went due, and
# which devices we've already shouted about. Both cleared when the window
# closes. In-memory on purpose — see solar_charge.balance_window_status.
_BALANCE_WINDOW_OPEN: dict[str, float] = {}
_BALANCE_STALL_LOGGED: set[str] = set()


def _balance_window_closed(device_sn: str) -> None:
    _BALANCE_WINDOW_OPEN.pop(device_sn, None)
    _BALANCE_STALL_LOGGED.discard(device_sn)


def _balance_due_for(device_sn: str, cfg: dict, main_soc: float | None):
    """Returns (balance_due, days_since_full, pack_spread_pp, stalled_days,
    full_charge) for the pack-balance gate.

    With the periodic full charge on (smart-charge `full_charge_enabled`,
    "Charge to 100% regularly") it REPLACES this controller's own balance
    rule (the owner's decision, 2026-12-04): the car is held only while the
    full charge holds it (due or running, at most a week of each due period
    without a grid run), and the calendar and spread triggers below and
    their stall window do not apply. `full_charge` is then its status (for
    the reason) and `days_since_full` counts from its last full charge
    (main and every pack at 100%). With it off, the rule below is as before.

    Two triggers open the window, each independently disabled with a 0:
    the calendar (`balance_every_days` since the main unit last reported
    full) and the live evidence (`balance_spread_trigger_pp` of max-min
    pack SOC). Whichever fires, the window closes the same way — the
    moment main reports the target again, which stamps completion and
    mutes the spread trigger for a day while the BMS settles.

    `stalled_days` is non-None only when the window overran
    `balance_max_window_days` without the rig ever getting there; the
    caller then gets balance_due=False (stop blocking the car) plus the
    age to report.
    """
    packs = state.battery_packs_by_sn.get(device_sn or "", [])
    spread_pp = solar_charge.pack_soc_spread_pp(packs)
    if _full_charge_setting_on(device_sn):
        _balance_window_closed(device_sn)
        full = _full_charge_car_status(device_sn)
        last = full.get("last_full_ts") if full else None
        days = None if last is None else (time.time() - last) / 86400.0
        if full_charge.holds_car(full):
            return True, days, spread_pp, None, full
        return False, days, spread_pp, None, None
    # Age-blind pre-check: only worth the last-full lookup below if some
    # trigger could still fire. The age-aware answer comes after it.
    spread_wide = solar_charge.spread_trigger_fired(cfg, spread_pp)
    bal_days = int(cfg.get("balance_every_days") or 0)
    if bal_days <= 0 and not spread_wide:
        _balance_window_closed(device_sn)
        return False, None, spread_pp, None, None
    target_pct = int(cfg.get("balance_target_main_pct") or 100)
    now = time.time()
    if main_soc is not None and float(main_soc) >= target_pct:
        # Live completion — the rig is full right now. Stamp and resume.
        _BALANCE_LAST_FULL[device_sn] = (now, int(now))
    cached = _BALANCE_LAST_FULL.get(device_sn)
    if cached is None or (now - cached[0]) > _BALANCE_CACHE_TTL_S:
        try:
            lf = state.energy.last_battery_full_ts(device_sn,
                                                   full_pct=target_pct)
        except Exception as e:
            log.debug("balance: last-full lookup failed for %s: %s",
                      device_sn, e)
            # Fail open on the CALENDAR trigger — it's the one that needs
            # the DB. A measured spread still deserves a window, so don't
            # bail out entirely; and don't poison the cache with a None,
            # which the next tick would read as "never been full" (i.e.
            # overdue) rather than "we couldn't look".
            if not spread_wide:
                _balance_window_closed(device_sn)
                return False, None, spread_pp, None, None
            cached = (now, None)
            bal_days = 0
        else:
            _BALANCE_LAST_FULL[device_sn] = (now, lf)
            cached = _BALANCE_LAST_FULL[device_sn]
    last_full = cached[1]
    days = None if last_full is None else (now - last_full) / 86400.0
    # No full charge in the lookback → overdue by definition (when the
    # calendar trigger is enabled at all).
    days_due = bal_days > 0 and (days is None or days >= bal_days)
    spread_due = solar_charge.spread_trigger_fired(cfg, spread_pp, days)
    if not (days_due or spread_due):
        _balance_window_closed(device_sn)
        return False, days, spread_pp, None, None

    opened, window_days, stalled = solar_charge.balance_window_status(
        config=cfg, opened_ts=_BALANCE_WINDOW_OPEN.get(device_sn), now_ts=now)
    _BALANCE_WINDOW_OPEN[device_sn] = opened
    if not stalled:
        _BALANCE_STALL_LOGGED.discard(device_sn)
        return True, days, spread_pp, None, None
    if device_sn not in _BALANCE_STALL_LOGGED:
        _BALANCE_STALL_LOGGED.add(device_sn)
        log.error(
            "balance: %s has held diversion OFF for %.1fd and the main unit "
            "still has not reported %d%% (pack spread %s, last full %s) — "
            "the rig may not be able to reach a full charge (dead/faulted "
            "pack, or not enough sun). Giving up on this attempt and "
            "resuming car diversion; will retry after %dd.",
            device_sn, window_days, target_pct,
            f"{spread_pp:.0f}pp" if spread_pp is not None else "unknown",
            f"{days:.1f}d ago" if days is not None else "never",
            int(cfg.get("balance_every_days") or 0),
        )
    return False, days, spread_pp, window_days, None
_PLUG_POWER_NOISE_FLOOR_W = 5.0      # below this, treat as "nothing plugged in"
_LEARNED_LOAD_PRESENT_RATIO = 0.5    # delta must stay ≥ half of learned to count


def _solar_charge_current_diverted_w(device_sn: str | None,
                                     current_output_w: float = 0.0) -> float:
    """Return the instantaneous solar-charge diversion rate (W) for this
    device.

    Three paths, in priority order:

    1. **Kasa emeter truth.** On plugs that support `current_consumption`
       (KP115/KP125M/EP25/HS110/HS300/KP405), `rs.plug_power_w` holds
       the live wattage cached by the 30s evaluate loop. Return it
       verbatim. Below a 5W noise floor → 0 (plug's own electronics).

    2. **Learned-load delta.** On plugs without emeter (EP10 / HS103
       / KP100), the no-load verifier captures the load that appeared
       at toggle-ON as `rs.learned_load_w` (= output_w − baseline at
       the moment verify passed). Per-tick we check whether the
       current delta is still at least half of that learned size:
         - delta ≥ learned/2 → car still drawing → return learned_load_w
           (constant during the session; we trust the size we measured
           at verification, not the noisy per-tick reading)
         - delta < learned/2 → car has disconnected; downstream draw
           collapsed back toward baseline → return 0

       This is the "calculate it when you turn the plug on, see the
       jump = plug load; if output goes back down → no car connected"
       algorithm.

    3. **Pre-verification / no-baseline.** When no measurement is
       available yet (verify hasn't completed, or `verify_pre_output_w`
       was never set), return 0. The previous behavior of falling
       back to `cfg.car_load_w` over-counted catastrophically when the
       per-bucket `min(div, out)` clamp dragged diverted_wh up to
       match output_wh — i.e. ALL Jackery output was logged as
       diverted, including idle inverter draw and ambient house loads.

    Returns 0 when the controller is off / not in active mode / plug
    off — those callers pass `solar_charge_diverted_w=0` to record().
    """
    if not device_sn:
        return 0.0
    try:
        cfg = solar_charge.get_config(device_sn)
        if cfg.get("mode") != "active":
            return 0.0
        rs = solar_charge.get_runtime(device_sn)
        if not rs.plug_is_on:
            return 0.0

        # Path 1 — Kasa emeter truth (when fresh).
        if rs.plug_power_w is not None and rs.plug_power_ts > 0:
            age = time.time() - rs.plug_power_ts
            if age <= _PLUG_POWER_FRESH_S:
                p = float(rs.plug_power_w)
                if p < _PLUG_POWER_NOISE_FLOOR_W:
                    return 0.0
                return p

        # Path 2 — learned-load delta tracker.
        if rs.learned_load_w is not None and rs.verify_pre_output_w is not None:
            learned = float(rs.learned_load_w)
            delta = float(current_output_w) - float(rs.verify_pre_output_w)
            if learned <= 0:
                return 0.0
            if delta >= learned * _LEARNED_LOAD_PRESENT_RATIO:
                # Car still drawing — report the learned load size,
                # NOT the noisy delta. Keeps house-load drift out.
                return learned
            # Delta has collapsed: car has disconnected (or never
            # really connected). Record zero diversion. The plug may
            # still be ON; the disconnect-detection feedback to the
            # controller (forcing OFF) is handled separately.
            return 0.0

        # Path 3 — no measurement available. Don't guess.
        return 0.0
    except Exception:
        return 0.0


def _solar_charge_target_sunrise_soc(device_sn: str | None) -> float:
    """Reuse smart_charge's target as the solar-charge floor (per the
    user's spec: 'use the same target the user already set'). Falls
    back to 40% if smart_charge has no config yet."""
    try:
        sc = smart_charge.get_config(device_sn) if device_sn else {}
        return float(sc.get("target_sunrise_soc_pct") or 40)
    except Exception:
        return 40.0


async def _solar_charge_evaluate(record: bool = True,
                                 device_sn: str | None = None):
    """Pull inputs the solar-charge controller needs, compute a Plan, and
    (in active mode) toggle the configured Kasa plug. Mirrors
    _smart_charge_evaluate but with inverted intent: divert surplus
    instead of import grid power."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn or not _portable_control_ready(device_sn):
        return None
    generation = state.account_generation
    cfg = solar_charge.get_config(device_sn)
    if cfg["mode"] == "off":
        return None

    # Pull current telemetry + forecast. Mirror the smart_charge path
    # closely so both controllers see the same view of reality.
    active_sn = state.device.device_sn if state.device else None
    if device_sn == active_sn:
        model_code = getattr(state.device, "model_code", None)
        status = state.last_status or {}
        if status.get("measurement_suspect") or _measurement_suspect(device_sn):
            return None
        main_soc = float(status.get("battery_percent") or 50)
        solar_w = float(status.get("solar_input_w") or 0)
        load_w = float(status.get("output_power_w") or 0)
        # ac_input_w (= the device's `acip` field) tells the controller
        # whether the Jackery is being grid-charged right now. If yes,
        # solar_charge must yield (see AC_INPUT_GRID_CHARGE_THRESHOLD_W
        # in solar_charge.py for the rationale).
        ac_input_w = float(status.get("ac_input_w") or 0)
        # last_update_ts is bumped on every successful poll; if we have
        # one, treat telemetry as fresh enough for the controller. The
        # actual cloud-stall timeout is enforced via last_update_ts
        # elsewhere (CLOUD_STALL_ALERT_S thresholding).
        telemetry_age_s = max(0.0,
                              time.time() - float(state.last_update_ts or time.time()))
    else:
        cloud = state.last_cloud_meta or {}
        devs_t = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
        entry = devs_t.get(device_sn) or {}
        t = entry.get("telemetry") or {}
        if t.get("measurement_suspect") or _measurement_suspect(device_sn):
            return None
        main_soc = float(t.get("battery_percent") or 50)
        solar_w = float(t.get("solar_input_w") or 0)
        load_w = float(t.get("output_power_w") or 0)
        ac_input_w = float(t.get("ac_input_w") or 0)
        # Per-device timestamps aren't tracked separately; use the
        # active-device last_update_ts as proxy.
        telemetry_age_s = max(0.0,
                              time.time() - float(state.last_update_ts or time.time()))
        devs = (cloud.get("devices") or []) if isinstance(cloud, dict) else []
        meta = next((d for d in devs if str(d.get("device_sn")) == device_sn), {})
        model_code = meta.get("model_code")

    # Forecast for the safety check. Reuse the same build_forecast call
    # path as smart_charge; the load profile is already cleaned of past
    # diversion via the fit_load_profile fix.
    # Target sunrise SOC (from smart_charge config — single source of
    # truth for both controllers). Read it up front because the
    # with-diversion forecast uses target+margin+hysteresis as the
    # simulator's "stop diverting" floor.
    target = _solar_charge_target_sunrise_soc(device_sn)
    # Inputs for the model-free overnight-reserve guard in compute_plan.
    # Computed unconditionally (the forecast try-block below may be
    # skipped on weather/location failure); sunrise_ts is filled in when
    # the forecast is available.
    sc_capacity = _total_capacity_wh(device_sn, model_code)
    sc_sunrise_ts = None

    loc = device_location.get() or {}
    predicted_sunrise_baseline = None
    predicted_sunrise_with_div = None
    predicted_min_baseline = None
    if loc.get("latitude"):
        try:
            weather = await weather_client.fetch_irradiance(
                loc["latitude"], loc["longitude"])
            if generation != state.account_generation or not _portable_control_ready(device_sn):
                return None
            if not weather.get("error"):
                starting_soc = _system_soc_pct(main_soc, device_sn, model_code)
                main_wh, pack_wh = _capacity_hints(device_sn)
                energy_hist = state.energy.history(
                    device_sn, hours=14 * 24, bucket_s=3600,
                    main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
                    include_calibration=True,
                )
                capacity = _total_capacity_wh(device_sn, model_code)

                # Two forecasts: BASELINE (controller off, natural drain)
                # vs WITH-DIVERSION (controller keeps the car charging until
                # SOC would drop below comfort_low). The controller's gate
                # uses with-diversion — that's the projection that actually
                # tells us "if I keep running, will I make sunrise?" The
                # baseline stays for display/audit.
                sc_tz_off = int(weather.get("utc_offset_seconds")
                                or device_location.get_tz_offset() or 0)
                sc_car_load_w = float(cfg.get("car_load_w") or 1400)
                sc_load_history = _load_history(device_sn, time.time())
                fcast_baseline = forecaster.build_forecast(
                    **_ac_metering_settings(device_sn),
                    energy_history=energy_hist,
                    weather_hourly=weather["hourly"],
                    starting_soc_pct=starting_soc,
                    capacity_wh=capacity,
                    ac_charge_floor_pct=None,
                    car_load_w=sc_car_load_w,
                    pack_count=_pack_count_for(device_sn),
                    utc_offset_seconds=sc_tz_off,
                    load_history=sc_load_history,
                )
                # The simulator's floor for distributing extra_load_w is
                # the controller's ON threshold (target + margin +
                # hysteresis). That's the level the simulator's
                # optimal-distribution trough should land at — leaving
                # just enough headroom that the controller's gate sees
                # the prediction as still safe. Using comfort_low here
                # would let the sim drive the trough to the hard floor,
                # which is too aggressive and creates the "predict 14%
                # therefore stay OFF forever" trap.
                sim_floor = (
                    float(target)
                    + float(cfg.get("safety_margin_pp") or 5)
                    + float(cfg.get("on_hysteresis_pp") or 3)
                )
                fcast_with_div = forecaster.build_forecast(
                    **_ac_metering_settings(device_sn),
                    energy_history=energy_hist,
                    weather_hourly=weather["hourly"],
                    starting_soc_pct=starting_soc,
                    capacity_wh=capacity,
                    ac_charge_floor_pct=None,
                    extra_load_w=sc_car_load_w,
                    extra_load_floor_pct=sim_floor,
                    car_load_w=sc_car_load_w,
                    pack_count=_pack_count_for(device_sn),
                    utc_offset_seconds=sc_tz_off,
                    load_history=sc_load_history,
                )

                def _sunrise_from(fcast):
                    if not fcast.get("ready"):
                        return None
                    fc_hours = fcast.get("forecast") or []
                    future = [h for h in fc_hours
                              if (h.get("ts") or 0) >= time.time()]
                    if not future:
                        return None
                    sunrise_ts = smart_charge._find_next_sunrise(future)
                    if not sunrise_ts:
                        return None
                    return smart_charge._predicted_sunrise_soc(future, sunrise_ts)

                predicted_sunrise_baseline = _sunrise_from(fcast_baseline)
                predicted_sunrise_with_div = _sunrise_from(fcast_with_div)
                # Sunrise timestamp for the overnight-reserve guard.
                _bl_future = [h for h in (fcast_baseline.get("forecast") or [])
                              if (h.get("ts") or 0) >= time.time()]
                sc_sunrise_ts = (smart_charge._find_next_sunrise(_bl_future)
                                 if _bl_future else None)
                # Cloudy-tomorrow guard input: the BASELINE forecast's
                # minimum predicted SOC through the NEXT day's recharge
                # (~36h), not just sunrise. A sunny-refill assumption
                # baked into the sunrise-only gate let the 07-12 evening
                # car charge proceed ahead of an overcast 07-13 that
                # drained the pack to 20% by midday.
                #
                # Deliberately the BASELINE (no-car) trajectory, NOT
                # fcast_with_div: the with-div simulator by design rides
                # its trough down to sim_floor (= target+margin+hyst,
                # 33% at default target 25), which sits at/below the
                # guard threshold — reading it would false-block sunny
                # days (permanent lockout when target+margin <
                # comfort_low). The natural household trajectory is the
                # honest "is a cloudy sag coming?" signal, independent
                # of the allocator's floor, and cannot be dragged down
                # by the injected car load itself (no circular
                # self-block).
                _now = time.time()
                _bl_window = [
                    h.get("predicted_soc")
                    for h in (fcast_baseline.get("forecast") or [])
                    if _now <= (h.get("ts") or 0) <= _now + SC_GUARD_HORIZON_S
                    and h.get("predicted_soc") is not None
                ]
                predicted_min_baseline = (min(_bl_window)
                                          if _bl_window else None)
        except Exception as e:
            log.debug("solar_charge forecast fetch failed: %s", e)

    rs = solar_charge.get_runtime(device_sn)
    now_ts = time.time()

    # --- Reconcile runtime with the bridge's inverter-protect trip ---
    # The bridge fires the Kasa plug OFF directly when output_power_w
    # crosses the threshold (sub-second from MQTT push). It does NOT
    # update solar_charge.RuntimeState — that's a separate process.
    # Without this reconcile, the controller would keep believing
    # plug_is_on=True for the rest of the cooldown window, logging
    # "already on; skip" decisions while the plug is actually OFF.
    #
    # Trust the overload timestamp: if it's newer than our last toggle,
    # the bridge took over more recently than we did. Treat as OFF.
    # Also clear verify_pre_output_w (no-load detection isn't valid for
    # an out-of-band OFF) and no_load_cooldown_until (the OFF wasn't a
    # no-load event).
    overload_state = solar_charge.read_overload_state()
    overload_entry = overload_state.get(device_sn, {})
    last_overload_ts = float(overload_entry.get("last_overload_ts") or 0)
    if last_overload_ts > rs.last_toggle_ts and rs.plug_is_on:
        log.info("solar_charge: reconciling runtime for %s — bridge fired "
                 "inverter-protect trip at ts=%.0f (load=%.0fW); marking "
                 "plug OFF in controller runtime",
                 device_sn, last_overload_ts,
                 float(overload_entry.get("load_w") or 0))
        solar_charge._update_runtime(
            device_sn,
            plug_is_on=False,
            last_toggle_ts=last_overload_ts,
            verify_pre_output_w=None,
            verify_deadline_ts=0.0,
            learned_load_w=None,
            no_load_cooldown_until=0.0,
        )
        rs = solar_charge.get_runtime(device_sn)  # re-read updated state
    plug_state_before = "on" if rs.plug_is_on else "off"

    # Refresh the cached plug power_w while the plug is ON, so the
    # 2-second telemetry write path can record the TRUE diverted_w
    # instead of guessing via output_w − baseline. Best-effort: Kasa
    # blips just leave the previous cache in place until the next tick.
    if rs.plug_is_on:
        host = cfg.get("kasa_device_host")
        if host:
            try:
                info = await kasa_client.status(host)
                if generation != state.account_generation or not _portable_control_ready(device_sn):
                    return None
                pw = info.get("power_w")
                solar_charge._update_runtime(
                    device_sn,
                    plug_power_w=(float(pw) if pw is not None else None),
                    plug_power_ts=time.time(),
                )
            except Exception as e:
                log.debug("solar_charge: plug power refresh failed for %s: %s",
                          device_sn, e)

    # --- No-load detection ---
    # Two gates:
    #  (1) If we're in a no-load cooldown after a recent failed verify,
    #      short-circuit to a "skip" plan so the controller doesn't
    #      immediately retry. The cooldown is configurable and exists
    #      so we don't slam the plug ON every tick when nothing's
    #      plugged in.
    #  (2) If a verification window is open (plug toggled ON recently
    #      and the deadline has passed), check whether output_w actually
    #      jumped enough to indicate a real load. If not, force OFF +
    #      set cooldown. Verification is bypassed when the controller
    #      already wants OFF for other reasons (no point checking load
    #      if we're stopping anyway).
    no_load_override_plan = None
    if rs.no_load_cooldown_until and rs.no_load_cooldown_until > now_ts:
        remaining = rs.no_load_cooldown_until - now_ts
        no_load_override_plan = solar_charge.Plan(
            action="skip", reason=(
                f"no-load cooldown active ({remaining:.0f}s remaining); "
                "nothing was drawing when the plug was last on — will retry"
            ),
            mode=cfg["mode"], decided_at=int(now_ts),
            current_soc_pct=_system_soc_pct(main_soc, device_sn, model_code),
            target_sunrise_soc_pct=target, solar_w=solar_w, load_w=load_w,
            car_load_w=cfg.get("car_load_w"),
            plug_state_before=plug_state_before,
        )

    if no_load_override_plan is None:
        # Household load = live output minus the EV charger when the plug
        # is ON (the controller knows it's pulling ~car_load_w). This is
        # what the battery would drain at if we stopped diverting now —
        # the input the overnight-reserve guard projects to sunrise.
        sc_car_w = float(cfg.get("car_load_w") or 0)
        household_load_w = max(0.0, load_w - (sc_car_w if rs.plug_is_on else 0.0))
        if smart_charge.get_config(device_sn).get("full_charge_enabled"):
            await _full_charge_warm(device_sn)
        (balance_due, days_since_full, pack_spread_pp,
         balance_stalled_days, full_charge_hold) = _balance_due_for(device_sn, cfg, main_soc)
        plan = solar_charge.compute_plan(
            config=cfg,
            current_soc_pct=_system_soc_pct(main_soc, device_sn, model_code),
            solar_w=solar_w, load_w=load_w,
            ac_input_w=ac_input_w,
            telemetry_age_s=telemetry_age_s,
            target_sunrise_soc_pct=target,
            predicted_sunrise_soc_with_diversion=predicted_sunrise_with_div,
            predicted_sunrise_soc_baseline=predicted_sunrise_baseline,
            capacity_wh=sc_capacity,
            hours_to_sunrise=(max(0.0, (sc_sunrise_ts - now_ts) / 3600.0)
                              if sc_sunrise_ts else None),
            household_load_w=household_load_w,
            predicted_min_soc_pct=predicted_min_baseline,
            guard_horizon_h=SC_GUARD_HORIZON_S / 3600.0,
            balance_due=balance_due,
            days_since_full=days_since_full,
            pack_spread_pp=pack_spread_pp,
            balance_stalled_days=balance_stalled_days,
            full_charge_due=full_charge_hold is not None,
            full_charge_reason=(full_charge_hold or {}).get("reason"),
            full_charge_stopping=bool((full_charge_hold or {}).get("stopping")),
        )
        plan = solar_charge.gate_min_hold(
            plan,
            last_toggle_ts=rs.last_toggle_ts,
            min_hold_s=cfg.get("min_hold_s") or 30,
            plug_state_before=plug_state_before,
        )
        # Pre-engage load ceiling. Refuse OFF→ON flips when current
        # system load is already at/above the configured ceiling.
        # Prevents engaging right as a heavy appliance fires.
        plan = solar_charge.gate_load_ceiling(
            plan,
            load_w=load_w,
            plug_state_before=plug_state_before,
            max_system_load_w=float(cfg.get("max_system_load_w") or 800),
        )
        # Inverter overload cooldown gate. The bridge fired the plug
        # OFF on the MQTT push the moment output_power_w exceeded the
        # per-device threshold (sub-second). This gate prevents the
        # eval loop from turning it back on until cooldown elapses
        # since the LAST high-load sample. `last_overload_ts` was read
        # at the top of this function (used to reconcile runtime first).
        plan = solar_charge.gate_inverter_protect(
            plan,
            last_overload_ts=last_overload_ts,
            cooldown_s=float(cfg.get("inverter_protect_cooldown_s") or 1800),
        )
    else:
        plan = no_load_override_plan

    # Verification check: if we recently toggled ON and the verify
    # deadline has passed, look at output_w now vs pre-toggle. If the
    # load didn't show up, force OFF + cooldown. This wins over the
    # plan we just computed.
    no_load_off_fired = False  # set when the OFF is due to no-load; the
                                # toggle path below uses this to KEEP the
                                # cooldown that was just set (the generic
                                # voluntary-OFF branch clears it).
    if (rs.plug_is_on
            and rs.verify_pre_output_w is not None
            and rs.verify_deadline_ts
            and now_ts >= rs.verify_deadline_ts):
        threshold = float(cfg.get("no_load_threshold_w") or 500)
        delta = load_w - rs.verify_pre_output_w
        if delta < threshold:
            cooldown_s = float(cfg.get("no_load_cooldown_s") or 900)
            log.info("solar_charge: no-load detected for %s (delta %.0fW < "
                     "%.0fW threshold) — forcing OFF, cooldown %.0fs",
                     device_sn, delta, threshold, cooldown_s)
            plan = solar_charge.Plan(
                action="off", reason=(
                    f"no-load detected: output_w jumped only {delta:.0f}W "
                    f"after plug ON (threshold {threshold:.0f}W); "
                    f"cooling down {cooldown_s:.0f}s before retry"
                ),
                mode=cfg["mode"], decided_at=int(now_ts),
                current_soc_pct=_system_soc_pct(main_soc, device_sn, model_code),
                target_sunrise_soc_pct=target, solar_w=solar_w, load_w=load_w,
                car_load_w=cfg.get("car_load_w"),
                plug_state_before=plug_state_before,
            )
            solar_charge._update_runtime(
                device_sn,
                verify_pre_output_w=None,
                verify_deadline_ts=0.0,
                learned_load_w=None,
                no_load_cooldown_until=now_ts + cooldown_s,
            )
            no_load_off_fired = True
        else:
            # Verification passed — clear the deadline flag (we've
            # confirmed the load showed up). KEEP verify_pre_output_w
            # as the running house-load baseline. ALSO record the
            # delta as `learned_load_w`: this is the size of the
            # load that just appeared, i.e. what the downstream plug
            # actually draws on THIS hardware. For non-emeter plugs
            # (EP10 etc) this learned value replaces the configured
            # car_load_w guess as the per-tick diverted_w and lets
            # `_solar_charge_current_diverted_w` detect disconnects
            # (delta collapsing back toward zero).
            solar_charge._update_runtime(
                device_sn,
                verify_deadline_ts=0.0,
                learned_load_w=max(0.0, delta),
            )

    if generation != state.account_generation or not _portable_control_ready(device_sn):
        return None
    executed = False
    if record and cfg["mode"] == "active" and plan.action in ("on", "off"):
        host = cfg.get("kasa_device_host")
        if host:
            try:
                await kasa_client.set_state(host, plan.action == "on")
                executed = True
                # If we just turned ON, schedule a no-load verification
                # check. Snapshot the CURRENT load_w as the pre-toggle
                # baseline; one cloud-poll cycle later, the next tick
                # will compare and detect a missing car.
                if plan.action == "on":
                    verify_delay = float(cfg.get("no_load_verify_delay_s") or 90)
                    solar_charge._update_runtime(
                        device_sn,
                        plug_is_on=True,
                        last_toggle_ts=now_ts,
                        verify_pre_output_w=load_w,
                        verify_deadline_ts=now_ts + verify_delay,
                    )
                else:
                    # Plug went OFF. Two flavors:
                    #  (a) no-load detector forced it (no_load_off_fired)
                    #      → KEEP the cooldown that was just set above
                    #  (b) any other reason (forecast undershoot, SOC
                    #      hit comfort_low, grid charging, etc.)
                    #      → clear cooldown so the next valid ON gate
                    #        isn't blocked
                    if no_load_off_fired:
                        # Keep no_load_cooldown_until untouched; just
                        # update the plug state + last_toggle_ts +
                        # clear the live-power cache (plug is OFF, no
                        # longer authoritative).
                        solar_charge._update_runtime(
                            device_sn,
                            plug_is_on=False,
                            last_toggle_ts=now_ts,
                            plug_power_w=None,
                            plug_power_ts=0.0,
                            learned_load_w=None,
                        )
                    else:
                        solar_charge._update_runtime(
                            device_sn,
                            plug_is_on=False,
                            last_toggle_ts=now_ts,
                            verify_pre_output_w=None,
                            verify_deadline_ts=0.0,
                            plug_power_w=None,
                            plug_power_ts=0.0,
                            learned_load_w=None,
                            no_load_cooldown_until=0.0,
                        )
            except Exception as e:
                log.warning("solar_charge Kasa toggle failed: %s", e)

    if generation != state.account_generation or not _portable_control_ready(device_sn):
        return None
    if record:
        try:
            state.energy.record_solar_charge_decision(
                device_sn=device_sn,
                plan=plan.to_dict(),
                executed=executed,
            )
        except Exception as e:
            log.warning("solar_charge: failed to record decision: %s", e)
    return plan


async def _solar_charge_hydrate_runtime():
    """On startup, force every configured solar_charge plug OFF.

    A container restart wipes the controller's in-memory plug_is_on
    cache. Two failure modes if we don't reset:
      1. Just hydrating from Kasa (plug_is_on = current Kasa state)
         doesn't help — the asymmetric SOC logic says "in the recovery
         band, hold current state," so a plug that's physically ON at
         restart-time keeps draining the battery even though the
         controller would never have started it at the current SOC.
      2. Defaulting to plug_is_on=False (the prior bug) means the
         controller thinks it's done when the plug is actually ON, so
         it never turns it off.

    The clean answer: treat every restart as "no session in progress."
    Force the Kasa plug OFF, set runtime to match, and let the next
    eval decide from scratch. If the controller really wants to be ON
    (SOC >= comfort_high, forecast OK), it'll re-engage within one
    30s tick. The brief gap is the cost of a clean state-reset and
    is acceptable.

    Best-effort: any failures (Kasa unreachable, no host configured)
    log a warning and leave runtime at its safe default (False)."""
    try:
        configs = solar_charge.get_all_configs()
    except Exception as e:
        log.debug("solar_charge hydrate: get_all_configs failed: %s", e)
        return
    # Restart resets the inverter-protect cooldown (user picked "no
    # persistence" — matches the rest of the runtime-reset semantics).
    # The forced-OFF below means even if a cooldown was active before
    # restart, we re-engage cleanly from the next eval tick.
    try:
        solar_charge.clear_overload_state()
    except Exception as e:
        log.debug("solar_charge hydrate: clear_overload_state failed: %s", e)
    for sn, cfg in configs.items():
        if not _portable_control_ready(sn):
            continue
        host = cfg.get("kasa_device_host")
        if not host or cfg.get("mode") == "off":
            continue
        try:
            # Force OFF — don't trust prior session state across restart.
            await kasa_client.set_state(host, False)
            solar_charge._update_runtime(
                sn, plug_is_on=False, last_toggle_ts=time.time(),
                plug_power_w=None, plug_power_ts=0.0,
                learned_load_w=None)
            log.info(
                "solar_charge hydrate: %s plug forced OFF on startup "
                "(Kasa %s); next eval will decide whether to re-engage",
                sn, host,
            )
        except Exception as e:
            log.warning(
                "solar_charge hydrate: %s Kasa force-off failed (%s); "
                "runtime defaults to plug_is_on=False. If the plug is "
                "physically ON, the next eval may not toggle it off.",
                sn, e,
            )


async def solar_charge_loop():
    """Periodic tick — every 30 seconds, evaluate solar-charge for every
    device with a per-device config saved (mode != off). Tighter than
    smart_charge's 5-minute cadence because solar conditions change fast
    (cloud cover) and the controller needs to react before draining the
    battery."""
    # Sync our runtime cache to the actual Kasa state before the first
    # eval. See _solar_charge_hydrate_runtime for why.
    # Wait for discovery so startup cannot reset a Home account's Kasa plugs
    # before the first monitor response. This loop does not block other tasks.
    while state.backend != "mock":
        _sync_cloud_metadata()
        if (state.last_cloud_meta or {}).get("devices"):
            break
        await asyncio.sleep(1)
    await _solar_charge_hydrate_runtime()
    bo = _backoff.LoopBackoff(max_s=10 * 60)
    while True:
        try:
            configs = solar_charge.get_all_configs()
            for sn, cfg in configs.items():
                if cfg.get("mode") == "off":
                    continue
                try:
                    await _solar_charge_evaluate(record=True, device_sn=sn)
                except Exception as e:
                    log.warning("solar_charge tick failed for %s: %s", sn, e)
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.warning("solar_charge loop iteration failed: %s", e)
        # 30s base cadence; bo backs off only on hard failures.
        await asyncio.sleep(bo.next_sleep(30))


# Per-device probe cadence after a failure: 5 min, 10, 20, 30, 30, ...
# Capped so we don't drift to every-few-hours and miss a recovery for
# an hour after the plug comes back. After a success, resets to 5 min.
KASA_RECONCILER_BASE_S = 5 * 60
KASA_RECONCILER_MAX_BACKOFF_S = 30 * 60


def _kasa_ui_signature(d: dict | None) -> tuple | None:
    """The user-visible bits of a Kasa device record. Used to decide
    whether a probe outcome warrants a WS broadcast — routine reconciler
    polls that don't change online/is_on/error don't need to wake every
    connected browser."""
    if not d:
        return None
    return (
        state.kasa.is_online(d),
        d.get("last_known_is_on"),
        d.get("last_error"),
    )


async def _kasa_update_probe_and_notify(host: str, **kwargs) -> None:
    """Wraps state.kasa.update_probe with a WS broadcast on user-visible
    state change. Cheap no-op when nothing changed (the common case
    during steady-state reconciler polls)."""
    before = _kasa_ui_signature(state.kasa.get(host))
    state.kasa.update_probe(host, **kwargs)
    after = _kasa_ui_signature(state.kasa.get(host))
    if before != after:
        await broadcast({
            "type": "kasa_updated",
            "data": {"host": host},
        })


async def kasa_reconciler_loop():
    """Periodically probe every saved Kasa plug and persist the
    outcome (last_seen, last_error, consecutive_failures) on the
    registry. Lets transient failures self-heal and surfaces
    persistent ones to the UI without making the user click around.

    Per-device exponential backoff so an offline plug doesn't get
    hammered every 5 min — but capped so a recovered plug isn't
    stuck offline forever (max wait between probes is 30 min)."""
    while True:
        try:
            now = time.time()
            for d in state.kasa.list_devices():
                fails = d.get("consecutive_failures") or 0
                last_failed = d.get("last_failed_ts") or 0
                # Exponential: 5min x 2^fails, capped. fails capped at
                # 5 to avoid overflow at extreme values.
                wait_s = min(
                    KASA_RECONCILER_BASE_S * (2 ** min(fails, 5)),
                    KASA_RECONCILER_MAX_BACKOFF_S,
                )
                if fails > 0 and (now - last_failed) < wait_s:
                    continue
                host = d.get("host")
                if not host:
                    continue
                try:
                    info = await kasa_client.status(host)
                    await _kasa_update_probe_and_notify(
                        host, success=True,
                        is_on=info.get("is_on"),
                        model=info.get("model"),
                        alias=info.get("alias"),
                    )
                except kasa_client.KasaConfigError as e:
                    # Bad creds or missing dep — actionable, not a flake.
                    # Surface at warning so it doesn't get lost in the
                    # info-level reconciler chatter.
                    await _kasa_update_probe_and_notify(
                        host, success=False, error=str(e),
                    )
                    log.warning("Kasa reconciler: %s misconfigured (%s)", host, e)
                except Exception as e:
                    # Transient (network blip, device busy). Per-device
                    # backoff handles repeats; log at info to keep the
                    # routine flake noise out of the warning channel.
                    await _kasa_update_probe_and_notify(
                        host, success=False, error=str(e),
                    )
                    log.info("Kasa reconciler: %s offline (%s)", host, e)
        except Exception as e:
            log.warning("kasa reconciler loop iteration failed: %s", e)
        await asyncio.sleep(KASA_RECONCILER_BASE_S)


def _db_pack_to_cloud_shape(row: dict) -> dict:
    """energy_db's per-row shape uses internal names; the UI + smart-charge
    expect the cloud's raw field names. Convert at the boundary so neither
    side has to know about the other.

    `it` (per-pack temp) is now carried through from the stored
    `internal_temp_c` so a restart-hydrated pack card shows the last
    known temp instead of a blank until the next live refresh. It's
    persisted for future algorithm use; the UI flags out-of-band values
    as untrusted and no logic consumes it yet."""
    return {
        "deviceSn": row.get("pack_sn"),
        "deviceOrder": row.get("device_order") or 0,
        "rb": row.get("soc_pct"),
        "ip": row.get("input_w"),
        "op": row.get("output_w"),
        "it": row.get("internal_temp_c"),
        "ec": row.get("error_code") or 0,
    }


def _hydrate_battery_packs_from_db() -> None:
    """Seed state.battery_packs_by_sn from the latest energy_db snapshot
    for every device so fresh boots paint the packs card immediately on
    device switch, not just for the device that was active at startup.
    Leaves last_packs_ts_by_sn at 0 so the poll loop refreshes on its
    first iteration."""
    try:
        for d in state.energy.list_devices():
            sn = d.get("device_sn")
            if not sn:
                continue
            rows = state.energy.latest_battery_packs(sn)
            if rows:
                state.battery_packs_by_sn[sn] = [
                    _db_pack_to_cloud_shape(r) for r in rows
                ]
                state.battery_pack_meta_by_sn[sn] = {
                    "fetched_at": rows[0].get("source_ts"),
                    "source": rows[0].get("source"),
                    "stale": True,
                    "observed_at": rows[0]["ts"],
                }
                if rows[0].get("source_ts"):
                    state.last_packs_db_source_ts_by_sn[sn] = rows[0]["source_ts"]
                log.info("Hydrated %d battery packs for %s from DB",
                         len(rows), sn)
    except Exception as e:
        log.debug("battery pack hydration skipped: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Starting Jackery monitor on backend=%s", state.backend)
    # Worker threads (pages) wake the smart-charge loop through this loop.
    state.loop = asyncio.get_running_loop()
    # Pre-load the last persisted pack snapshot so the UI shows something
    # immediately on subsequent boots (live refresh overwrites within seconds).
    _hydrate_battery_packs_from_db()
    # try to connect at startup, but don't block app boot if it fails
    asyncio.create_task(connect_device())
    state.poll_task = asyncio.create_task(poll_loop())
    state.smart_charge_task = asyncio.create_task(smart_charge_loop())
    state.solar_charge_task = asyncio.create_task(solar_charge_loop())
    # Daily AI-insights auto-run is intentionally NOT started here.
    # The /api/algorithm/review_now endpoint still works for on-demand
    # reviews; this commit just removes the background daily trigger.
    # `advisor_routes.advisor_loop` and `advisor_trigger_hour` are kept
    # in place so re-enabling is a one-line change once we wire up the
    # per-device opt-in checkbox.
    state.kasa_reconciler_task = asyncio.create_task(kasa_reconciler_loop())
    state.forecast_recorder_task = asyncio.create_task(forecast_recorder_loop())
    lg_tasks = [asyncio.create_task(lg_thinq.poll_loop(state.smart_charge_wake.set)),
                asyncio.create_task(lg_thinq.enforce_loop(_portable_control_ready))]
    # Backup runs daily at the user-configured local time. The schedule
    # callback re-reads settings on every iteration so the user can
    # change the time at runtime without an app restart.
    state.backup_task = asyncio.create_task(
        backup.backup_loop(
            get_schedule=lambda: user_settings.get("backup_schedule_hour"),
            get_keep_count=lambda: user_settings.get("backup_keep_count"),
        ),
    )
    state.alerts_task = asyncio.create_task(alerts_loop())
    # "Update available" for the iPhone app, once per build to each phone
    # that is behind, and the production push check (app_update.py).
    state.update_notices = app_update.Notices()
    state.update_notices_task = asyncio.create_task(state.update_notices.run())
    yield
    for task in lg_tasks:
        task.cancel()
    await asyncio.gather(*lg_tasks, return_exceptions=True)
    if state.poll_task:
        state.poll_task.cancel()
    if getattr(state, "smart_charge_task", None):
        state.smart_charge_task.cancel()
    if getattr(state, "solar_charge_task", None):
        state.solar_charge_task.cancel()
    if getattr(state, "kasa_reconciler_task", None):
        state.kasa_reconciler_task.cancel()
    if getattr(state, "forecast_recorder_task", None):
        state.forecast_recorder_task.cancel()
    if getattr(state, "backup_task", None):
        state.backup_task.cancel()
    if getattr(state, "alerts_task", None):
        state.alerts_task.cancel()
    if getattr(state, "update_notices_task", None):
        state.update_notices_task.cancel()
    try:
        await state.client.disconnect()
    except Exception:
        pass


app = FastAPI(title="Jackery 5000 Plus Monitor", lifespan=lifespan)
app.include_router(lg_thinq_routes.router)
# The iPhone app updates itself: the update check, install links and their
# three public routes (app_update.py). In memory: a restart forgets links.
app.state.update_links = app_update.Links(clock=time.time)
app.include_router(app_update.router(app.state.update_links))


@app.middleware("http")
async def _no_store_api_responses(request, call_next):
    """Dynamic API data must never be cached — by the browser or an
    intermediary (we sit behind Cloudflare). Without an explicit header,
    a stale `/api/forecast` (e.g. an empty one captured during a weather
    outage) can keep being served to the client long after the origin
    recovered — which reads as "the forecast isn't updating."
    """
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


api_auth.install(
    app, WEB_DIR,
    # Pre-auth restore: lets a fresh install pull data from backup
    # before creating an admin account. The endpoint itself verifies
    # auth.has_user() == False — see _require_no_user().
    # An install link's page, manifest and IPA (/api/app/update/<token>/…):
    # iOS's installer sends no cookie; the token is the credential.
    extra_public_prefixes=("/api/backup/setup_restore/", app_update.UPDATE_LINKS),
)

# Advisor routes + daily loop. The helpers tuple injects the three
# server-side capacity functions so advisor_routes doesn't need to
# import server.py (which would create a circular dep).
_advisor_helpers = advisor_routes.AdvisorHelpers(
    total_capacity_wh=_total_capacity_wh,
    capacity_hints=_capacity_hints,
    system_soc_pct=_system_soc_pct,
    is_read_only=lambda sn: not _portable_control_ready(sn),
    smart_charge_config=lambda sn: {**smart_charge.get_config(sn),
                                    "max_charge_w": _learned_charge_rate(sn)["value"]},
)
advisor_routes.install(app, state, _advisor_helpers)


@app.get("/api/status")
def api_status(request: Request):
    view_id = request.cookies.get(VIEW_DEVICE_COOKIE)
    return serialize_status(view_device_id=view_id)


@app.post("/api/reconnect")
async def api_reconnect():
    try:
        await state.client.disconnect()
    except Exception:
        pass
    state.device = None
    ok = await connect_device()
    return {"ok": ok, "error": state.connection_error, "backend": state.backend}


@app.get("/api/devices/params")
def api_devices_params(device_sn: str | None = None,
                        debug_key: str | None = None):
    """Return every resolvable per-device parameter, with source +
    confidence. The Device tab renders this as a "Learned parameters"
    panel: each row shows the value, where it came from
    (user/fit/probe/catalog/default/unknown), and an override field.

    The resolution ladder lives in `resolve_device_param`. The keys
    exposed here are `energy_db.DEVICE_PARAM_KEYS`, so adding a new
    resolvable param automatically gets it into the UI.

    `debug_key`: when set to a fit-backed param name, returns the
    actual samples that fed the fit so you can inspect why a value
    landed where it did. Currently supported for max_charge_w."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    out = []
    for key, meta in energy_db.DEVICE_PARAM_KEYS.items():
        resolved = resolve_device_param(device_sn, key)
        out.append({"key": key, **meta, **resolved})
    response: dict[str, Any] = {
        "device_sn": device_sn,
        "params": out,
        # Expose the resolution context so the UI can show "we're
        # using tz_offset=-28800s" — useful when debugging why a fit
        # is producing weird values (a 0 here often means the user's
        # location wasn't set, which breaks the night-band fallback).
        "tz_offset_seconds": int(device_location.get_tz_offset() or 0),
    }
    if debug_key == "max_charge_w":
        try:
            rate = _learned_charge_rate(device_sn)
            response["debug"] = {
                "key": "max_charge_w",
                "tz_offset_seconds": device_location.get_tz_offset(),
                "n_used_in_fit": rate["n_samples"],
                "samples": rate["samples"],
            }
        except Exception as e:
            response["debug"] = {"key": "max_charge_w", "error": str(e)}
    return response


@app.post("/api/devices/params")
async def api_devices_params_set(req: Request):
    """Manually override a per-device parameter. Body: {device_sn, key,
    value}. Writes a 'user' row that takes priority over fit/probe/
    catalog. Pass value=null to clear (resolver falls back to next
    ladder step)."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON body") from None
    device_sn = body.get("device_sn")
    key = body.get("key")
    value = body.get("value")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn or not key:
        raise HTTPException(400, "device_sn and key required")
    if key not in energy_db.DEVICE_PARAM_KEYS:
        raise HTTPException(400, f"unknown param key: {key!r}")
    if key == "max_charge_w":
        raise HTTPException(400, "AC charging rate is learned automatically and cannot be overridden")
    if value is None:
        state.energy.clear_device_param(device_sn, key)
    else:
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise HTTPException(400, "value must be numeric or null") from None
        state.energy.set_device_param(device_sn, key, v, source="user",
                                      note="set via Device tab")
    return {"device_sn": device_sn, "key": key,
            **resolve_device_param(device_sn, key)}


@app.post("/api/devices/params/refit")
async def api_devices_params_refit(req: Request):
    """Force-clear any cached fit/probe/catalog row and re-resolve.
    Useful when you've just deployed a fit improvement and want to see
    the new value immediately instead of waiting for next call."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON body") from None
    device_sn = body.get("device_sn")
    key = body.get("key")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn or not key:
        raise HTTPException(400, "device_sn and key required")
    if key not in energy_db.DEVICE_PARAM_KEYS:
        raise HTTPException(400, f"unknown param key: {key!r}")
    # Drop the stored row (if any) and clear the in-process history
    # memo so the live fit picks up the latest data.
    state.energy.clear_device_param(device_sn, key)
    _param_fit_cache.pop((device_sn, "_history"), None)
    _charge_rate_cache.pop((state.account_generation, device_sn), None)
    return {"device_sn": device_sn, "key": key,
            **resolve_device_param(device_sn, key)}


@app.get("/api/devices/probe_results")
def api_devices_probe_results(device_sn: str | None = None):
    """Return the latest auto-probe results for one device — the raw
    cloud responses we collected when we first noticed an unknown
    model_code, plus any capacity candidates the heuristic extractor
    found. The Device tab uses this to render a "we found 5040 Wh in
    /v1/device/info, use it?" prompt for unknown-model setups."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"error": "no device", "found": False}
    result = state.auto_probe_results.get(device_sn)
    if not result:
        return {"device_sn": device_sn, "found": False,
                "in_flight": device_sn in state.auto_probe_in_flight}
    return {"device_sn": device_sn, "found": True,
            "in_flight": device_sn in state.auto_probe_in_flight, **result}


@app.post("/api/devices/probe_now")
async def api_devices_probe_now(device_sn: str | None = None):
    """Manually trigger an auto-probe for one device. Useful when the
    automatic trigger missed (e.g. the bridge wasn't ready when the
    device was first seen)."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    cloud_meta = state.last_cloud_meta or {}
    devs = cloud_meta.get("devices") or []
    target = next((d for d in devs if d.get("device_sn") == device_sn), None)
    if not target:
        raise HTTPException(404, "device not found in current cloud_meta")
    mc = target.get("model_code")
    device_id = target.get("device_id")
    if not device_id:
        raise HTTPException(400, "no device_id available for this device")
    asyncio.create_task(_auto_probe_device(
        device_sn, device_id, int(mc) if mc is not None else 0,
        target.get("model_name") or target.get("name") or "",
    ))
    return {"device_sn": device_sn, "started": True}


@app.get("/api/devices")
def api_devices():
    """Return the list of devices on the user's Jackery account.

    Each device is annotated with `model_recognized` (whether its
    model_code is in the bundled `models.json` catalog) and
    `inferred_capacity_wh` (the capacity we'd use if no per-device
    override exists). The Device tab uses these to show a "help us add
    this model" banner when a new device shows up that isn't yet in the
    catalog — see README's "Adding a new Jackery model" for the PR
    workflow."""
    cloud_meta = state.last_cloud_meta or {}
    raw = cloud_meta.get("devices") or []
    annotated = []
    for d in raw:
        if not isinstance(d, dict):
            annotated.append(d)
            continue
        mc = d.get("model_code")
        recognized = (mc is not None
                      and int(mc) in forecaster.BATTERY_CAPACITY_WH)
        annotated.append({
            **d,
            "model_recognized": recognized,
            "inferred_capacity_wh": forecaster.battery_capacity_wh(mc),
        })
    return {
        "devices": annotated,
        "selected_device_id": cloud_meta.get("selected_device_id"),
    }


@app.get("/api/energy/today")
def api_energy_today(device_sn: str | None = None):
    """Today card only: bounded reads independent of lifetime calculations."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    return _cached_today_totals(device_sn, wait=True) if device_sn else {"device_sn": None}


@app.get("/api/energy/totals")
def api_energy_totals(device_sn: str | None = None):
    """Lifetime + today + 7d + 30d totals + dollar savings.
       If device_sn omitted, returns totals for the currently-active device."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "lifetime": {"input_wh": 0, "output_wh": 0}}
    return _cached_energy_totals(device_sn, wait=True)


@app.get("/api/cost/plan")
def api_cost_get():
    """Return the saved plan plus the list of presets the UI can offer."""
    return {"plan": cost_module.get_plan(), "presets": cost_module.list_presets()}


@app.post("/api/cost/plan")
async def api_cost_set(req: Request):
    """Persist a new electricity plan. Body shape per cost.py docstring."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    saved = cost_module.set_plan(body if isinstance(body, dict) else {})
    if saved is None:
        raise HTTPException(status_code=400, detail="invalid plan shape")
    state.dashboard_cache.clear()
    state.today_dashboard_cache.clear()
    return {"plan": saved}


@app.get("/api/energy/history")
def api_energy_history(hours: int = 24, device_sn: str | None = None):
    """Time-series energy history for a device.
       hours: 6, 24, 168 (=7d), 720 (=30d). Bucket size auto-scales."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "history": []}
    hours = max(1, min(hours, 24 * 365))
    # Auto-pick a sensible bucket size: ~120 points across the window
    bucket_s = max(60, (hours * 3600) // 120)
    # Capacity hints add `system_soc` (main unit plus packs) to each row;
    # `battery_pct` alone is the main unit only.
    main_wh, pack_wh = _capacity_hints(device_sn)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": state.energy.history(device_sn, hours=hours, bucket_s=bucket_s,
                                        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh),
    }


@app.get("/api/energy/devices")
def api_energy_devices():
    """All devices ever recorded, with their totals (for cross-device comparison)."""
    reader = state.energy.readonly_reader()
    return {"devices": state.dashboard_cache.get(
        ("all_totals", state.account_generation), reader.all_totals, wait=True,
    ) or []}


@app.get("/api/energy/daily")
def api_energy_daily(device_sn: str | None = None, days: int = 90):
    """Per-local-day energy rollups for the Energy tab's daily view.
       days: window length in days, clamped to [1, 365] (default 90).
       Records (peak solar day, etc.) are computed client-side."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "days": 0, "tz_offset_s": 0, "daily": []}
    days = max(1, min(days, 365))
    tz_offset_s = int(device_location.get_tz_offset() or 0)
    return {
        "device_sn": device_sn,
        "days": days,
        "tz_offset_s": tz_offset_s,
        "daily": state.dashboard_cache.get(
            ("daily", state.account_generation, device_sn, days, tz_offset_s),
            lambda: state.energy.readonly_reader().daily_rollup(
                device_sn, days=days, tz_offset_s=tz_offset_s), wait=True,
        ) or [],
    }


async def _build_and_record_forecast(device_sn: str | None) -> dict:
    """Resolve per-device context (model_code, current SOC, capacity)
    and build a forecast, persisting the resulting predictions to
    `prediction_accuracy` when ready. Shared by `/api/forecast` and the
    `forecast_recorder_loop` background task so both paths produce
    identical prediction rows.

    Returns the full response dict the API surfaces, including
    {error, configured} sentinels so the API can pass it through and
    the background loop can log a single line."""
    if _is_home_device(device_sn):
        return {"supported": False, "ready": False, "configured": False,
                "error": "Jackery Home REST monitoring does not support portable energy forecasts"}
    account_state = state
    generation = account_state.account_generation

    def current_account():
        return (state is account_state and generation == state.account_generation
                and not _is_home_device(device_sn))

    account_changed = {"configured": True, "ready": False,
                       "error": "Cloud account changed while loading; refresh the forecast"}
    loc = device_location.get()
    if not loc:
        return {"error": "location not set", "configured": False}

    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"error": "no active device", "configured": True}
    entry = ((state.last_cloud_meta or {}).get("devices_telemetry") or {}).get(device_sn) or {}
    telemetry = entry.get("telemetry") or (
        state.last_status if state.device and state.device.device_sn == device_sn else {}) or {}
    if telemetry.get("measurement_suspect") or _measurement_suspect(device_sn):
        return {"configured": True, "ready": False,
                "error": "Frozen cloud measurements; awaiting live data after reconnection"}

    # Resolve model_code + current SOC from the *requested* device's
    # cloud_meta entry, not from `state.device` — otherwise asking
    # about a secondary device while bridge-active is the primary
    # mixes the two devices' data into one forecast.
    bridge_active_sn = state.device.device_sn if state.device else None
    bridge_is_target = bridge_active_sn and str(bridge_active_sn) == str(device_sn)
    model_code: int | None = None
    main_soc = 50.0
    cloud = state.last_cloud_meta or {}
    if bridge_is_target:
        model_code = getattr(state.device, "model_code", None)
        if state.last_status and state.last_status.get("battery_percent") is not None:
            main_soc = float(state.last_status["battery_percent"])
    else:
        for d in (cloud.get("devices") or []):
            if str(d.get("device_sn")) == str(device_sn):
                mc = d.get("model_code")
                model_code = int(mc) if mc is not None else None
                break
        entry = (cloud.get("devices_telemetry") or {}).get(device_sn) or {}
        tele = entry.get("telemetry") or {}
        if tele.get("battery_percent") is not None:
            main_soc = float(tele["battery_percent"])

    capacity = _total_capacity_wh(device_sn, model_code)
    starting_soc = _system_soc_pct(main_soc, device_sn, model_code)
    main_wh, pack_wh = _capacity_hints(device_sn)

    reader = state.energy.readonly_reader()
    energy_hist = await asyncio.to_thread(
        reader.history,
        device_sn, hours=14 * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
        include_calibration=True,
    )
    if not current_account():
        return account_changed
    weather = await weather_client.fetch_irradiance(loc["latitude"], loc["longitude"])
    if not current_account():
        return account_changed
    if weather.get("error"):
        # Surface a clear, user-facing reason instead of a blank forecast.
        # The raw exception (e.g. httpx ConnectTimeout) goes to the detail
        # field / logs; the heading stays readable.
        return {"error": "Weather service unreachable (Open-Meteo)",
                "error_detail": str(weather["error"]),
                "configured": True}

    now = time.time()
    cfg = smart_charge.get_config(device_sn)
    lg_context = lg_thinq.planning_context(cfg, now_ts=now)
    evidence = await asyncio.to_thread(reader.planning_evidence, device_sn, now_ts=now)
    if not current_account():
        return account_changed
    result = await asyncio.to_thread(
        forecaster.build_forecast,
        **_ac_metering_settings(device_sn),
        energy_history=energy_hist,
        weather_hourly=weather["hourly"],
        starting_soc_pct=starting_soc,
        capacity_wh=capacity,
        ac_charge_floor_pct=_smart_charge_floor_pct(device_sn),
        car_load_w=_car_load_w(device_sn),
        pack_count=_pack_count_for(device_sn),
        now_ts=now,
        recent_power=evidence["power"],
        load_hold_until_ts=(lg_context or {}).get("charge_not_before_ts"),
        appliance_active=bool((lg_context or {}).get("blocked_now")),
        utc_offset_seconds=int(weather.get("utc_offset_seconds")
                               or device_location.get_tz_offset() or 0),
    )
    if not current_account():
        return account_changed
    # Only persist when the forecast is actually fit — recording an
    # empty placeholder would corrupt prediction-accuracy analytics.
    if result.get("ready"):
        await asyncio.to_thread(account_state.energy.record_forecast, device_sn,
                                time.time(), result["forecast"], should_record=current_account)
        if not current_account():
            return account_changed
        await _update_daily_summary(
            device_sn, result,
            int(weather.get("utc_offset_seconds") or device_location.get_tz_offset() or 0),
        )
    # Today's actual solar so far — used by the day-strip "Today" tile
    # to show full-day total (actual past + forecast remaining) rather
    # than just the forward-looking remainder. Without this the user
    # sees e.g. "12 kWh" labeled "Today" when they've already harvested
    # 15+ kWh by mid-afternoon.
    today_actual_solar_wh = 0.0
    try:
        today_actual_solar_wh = await asyncio.to_thread(reader.today_solar_wh, device_sn)
    except Exception as e:
        log.debug("today_actual_solar_wh fetch failed for %s: %s", device_sn, e)
    if not current_account():
        return account_changed
    return {
        "device_sn": device_sn,
        "low_battery_threshold": user_settings.get("low_battery_threshold"),
        "main_soc_pct": main_soc,
        "system_soc_pct": starting_soc,
        "pack_count": len(state.battery_packs_by_sn.get(device_sn, [])),
        "today_actual_solar_wh": today_actual_solar_wh,
        # Flag when the forecast is running on the observation-derived
        # fallback (live weather API unreachable) so the UI can note it.
        "weather_synthetic": bool(weather.get("synthetic")),
        "weather_stale": bool(weather.get("stale")),
        **result,
        "configured": True,
    }


@app.get("/api/forecast")
async def api_forecast(device_sn: str | None = None, _diag: int = 0):
    """SOC forecast for the next ~5 days based on weather + per-device history.

    Returns the simulated SOC curve plus the fitted model coefficients so the
    UI can show how confident the prediction is.

    `_diag=1` augments the response with `idle_window_diag`, a per-rejection-
    reason breakdown for the inverter-overhead-fit gate. Use this when a
    device is stuck in `calibrating` and you want to know which usage
    pattern is the blocker (e.g. AC always plugged in vs solar always
    connected vs loads too light)."""
    _require_portable_device(device_sn)
    result = await _build_and_record_forecast(device_sn)
    if _diag and device_sn:
        try:
            main_wh, pack_wh = _capacity_hints(device_sn)
            ehist = state.energy.history(
                device_sn, hours=14 * 24, bucket_s=3600,
                main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
            )
            result["idle_window_diag"] = forecaster.diagnose_idle_windows(ehist)
        except Exception as e:
            log.debug("forecast diag failed: %s", e)
            result["idle_window_diag"] = {"error": str(e)}
    return result


# Hourly cadence for the periodic forecast recorder. The advisor's
# accuracy join needs predictions that have aged into the past — at
# this cadence each device gets ~24 fresh prediction snapshots per
# day, plenty for the lead-time-bucket MAE summaries even when smart-
# charge is off and the user never opens the Forecast tab. Open-Meteo
# itself updates hourly, and weather_client caches between calls so
# multi-device accounts don't re-hit the API.
FORECAST_RECORDER_INTERVAL_S = 3600
# Wait for the bridge to populate cloud_meta + state.device before
# the first iteration; otherwise we'd skip that pass with "no
# devices" warnings on every container restart.
FORECAST_RECORDER_INITIAL_DELAY_S = 90


async def _record_forecasts_for_all_devices(*, sunset_only: bool = False) -> None:
    """Build + persist a forecast for every device on the account that
    we have recent cloud_meta for. Skips devices whose forecaster isn't
    ready (returns ready=False); those will start landing rows once
    enough history accumulates. Errors are caught per-device so one
    bad device can't sink the rest of the iteration."""
    cloud = state.last_cloud_meta or {}
    devs = cloud.get("devices") or []
    if not devs:
        log.debug("forecast_recorder: no devices in cloud_meta yet, skipping")
        return
    if not device_location.get():
        log.debug("forecast_recorder: location not set, skipping")
        return
    recorded = skipped = 0
    for d in devs:
        sn = d.get("device_sn")
        if not sn:
            continue
        try:
            if sunset_only and not state.energy.sunset_forecast_due(sn):
                continue
            result = await _build_and_record_forecast(sn)
            if result.get("ready") and result.get("forecast"):
                recorded += 1
            else:
                skipped += 1
        except Exception as e:
            log.warning("forecast_recorder: build for %s failed: %s", sn, e)
            skipped += 1
    if recorded or skipped:
        log.info("forecast_recorder: recorded predictions for %d device(s); skipped %d (calibrating or error)",
                 recorded, skipped)


async def forecast_recorder_loop() -> None:
    """Record hourly forecasts even without charging or dashboard traffic.

    Check for uncaptured sunset snapshots every five minutes; only build
    an extra forecast for devices currently in their sunset capture window.
    """
    await asyncio.sleep(FORECAST_RECORDER_INITIAL_DELAY_S)
    bo = _backoff.LoopBackoff(max_s=4 * 3600)
    next_regular = 0.0
    while True:
        try:
            regular_due = time.time() >= next_regular
            await _record_forecasts_for_all_devices(sunset_only=not regular_due)
            if regular_due:
                next_regular = time.time() + FORECAST_RECORDER_INTERVAL_S
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.warning("forecast_recorder loop iteration failed: %s", e)
        await asyncio.sleep(bo.next_sleep(300))


class AccuracyBucket(TypedDict, total=False):
    """One row of the prediction-accuracy summary table. `n` is the
    sample count in this lead-time bucket; `mae` is the mean absolute
    error after summing; `bias` is the signed mean of (predicted -
    actual), so a negative bias = under-prediction. `sum_err` and
    `sum_signed` are transient accumulators stripped before return —
    declared `total=False` so the cleaned shape still type-checks."""
    n: int
    mae: float
    bias: float
    sum_err: float
    sum_signed: float


def _bucket_accuracy(samples: list[dict]) -> dict[str, AccuracyBucket]:
    """Aggregate prediction-accuracy rows into MAE+bias-per-lead-bucket.
    Pure; no I/O. Used for both the legacy 14d summary and the post-fix
    slice. `bias` is the signed mean of (predicted - actual): negative
    means the model systematically under-predicts SOC, which MAE alone
    would hide if errors are roughly symmetric in magnitude."""
    summary: dict[str, AccuracyBucket] = {}
    for s in samples:
        h = s["lead_time_h"]
        bucket = "≤6h" if h <= 6 else "≤24h" if h <= 24 else "≤72h" if h <= 72 else ">72h"
        b = summary.setdefault(bucket, {"n": 0, "sum_err": 0.0, "sum_signed": 0.0})
        b["n"] += 1
        b["sum_err"] += s["error"]
        b["sum_signed"] += float(s["predicted_soc"]) - float(s["actual_soc"])
    for b in summary.values():
        b["mae"] = round(b["sum_err"] / b["n"], 2) if b["n"] else 0
        b["bias_pp"] = round(b["sum_signed"] / b["n"], 2) if b["n"] else 0
        del b["sum_err"]
        del b["sum_signed"]
    return summary


@app.get("/api/forecast/accuracy")
def api_forecast_accuracy(device_sn: str | None = None,
                          since_ts: int | None = None):
    """Predicted vs actual SOC for past forecasts. Joins each saved
    prediction to the average actual battery_pct in the ±30 min window
    around its target. Useful for evaluating how the model improves
    as more data accumulates.

    Returns two summaries:
      - `summary`: legacy 14d window over ALL stored predictions
        (including any made by older code versions)
      - `summary_post_fix`: same buckets restricted to predictions made
        AT OR AFTER the forecaster's most recent breaking change
        (`FORECASTER_BREAKING_CHANGE_TS`). This is the more honest
        signal of current model behavior.

    `since_ts`: optional override for the post-fix cutoff. Defaults
    to FORECASTER_BREAKING_CHANGE_TS when not provided."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {
            "device_sn": None, "samples": [],
            "summary": {}, "summary_post_fix": {},
            "cutoff_ts": FORECASTER_BREAKING_CHANGE_TS,
        }
    main_wh, pack_wh = _capacity_hints(device_sn)
    samples = state.energy.prediction_accuracy(
        device_sn,
        main_capacity_wh=main_wh,
        pack_capacity_wh=pack_wh,
    )
    cutoff = int(since_ts) if since_ts is not None else FORECASTER_BREAKING_CHANGE_TS
    samples_post_fix = [s for s in samples if (s.get("made_at") or 0) >= cutoff]
    return {
        "device_sn": device_sn,
        "samples": samples,
        "summary": _bucket_accuracy(samples),
        "summary_post_fix": _bucket_accuracy(samples_post_fix),
        "cutoff_ts": cutoff,
    }


@app.get("/api/diagnostics/row_soc")
def api_diagnostics_row_soc():
    """Telemetry on whether forecaster._row_soc() is walking system_soc
    (capacity-weighted across packs) or silently falling back to
    main-pack battery_pct on multi-pack rigs. The latter is the failure
    mode advisor flagged 2026-05-06: _cached_history() and the advisor
    bundle drop the capacity-hint kwargs into history(), so system_soc
    is never attached to the rows the resolver fits consume.

    Lifetime counters track _row_soc's selection across every call;
    last_fit_window is the delta captured during the most recent fit
    (whichever of fit_drain_model / fit_inverter_overhead_pct /
    fit_charge_efficiency ran last). For each known device we also
    surface capacity hints + a count of pack snapshots in the last
    14 days, since "no system_soc" can be either a missing-kwarg bug
    or a missing-pack-snapshots data gap."""
    stats = forecaster.get_row_soc_stats()
    last_at = stats.get("last_fit_at")
    stats["last_fit_at_iso"] = (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(last_at)))
        if last_at else None
    )
    win = stats.get("last_fit_window") or {}
    win_total = (
        int(win.get("system_soc_hits", 0))
        + int(win.get("battery_pct_fallbacks", 0))
        + int(win.get("none_returns", 0))
    )
    life_total = (
        int(stats.get("system_soc_hits", 0))
        + int(stats.get("battery_pct_fallbacks", 0))
        + int(stats.get("none_returns", 0))
    )
    fallback_ratio_lifetime = (
        round(stats["battery_pct_fallbacks"] / life_total, 4)
        if life_total else None
    )
    fallback_ratio_last_fit = (
        round(int(win.get("battery_pct_fallbacks", 0)) / win_total, 4)
        if win_total else None
    )
    if win_total == 0:
        verdict = "no_data"
    elif int(win.get("system_soc_hits", 0)) / win_total >= 0.9:
        verdict = "system_soc_dominant"
    elif int(win.get("battery_pct_fallbacks", 0)) / win_total >= 0.9:
        verdict = "fallback_dominant"
    else:
        verdict = "mixed"

    since_ts = int(time.time()) - 14 * 86400
    devices: list[dict] = []
    for d in state.energy.list_devices():
        sn = d.get("device_sn")
        if not sn:
            continue
        main_wh, pack_wh = _capacity_hints(sn)
        pack_health = state.energy.pack_snapshot_summary(sn, since_ts)
        devices.append({
            "device_sn": sn,
            "model_code": d.get("model_code"),
            "model_name": d.get("model_name"),
            "main_capacity_wh": main_wh,
            "pack_capacity_wh": pack_wh,
            "n_pack_snapshots_14d": pack_health["n_pack_snapshots"],
            "distinct_packs_seen": pack_health["distinct_packs_seen"],
            "distinct_orders_seen": pack_health["distinct_orders_seen"],
            "latest_pack_snapshot_ts": pack_health["latest_ts"],
        })

    return {
        "stats": stats,
        "interpretation": {
            "fallback_ratio_lifetime": fallback_ratio_lifetime,
            "fallback_ratio_last_fit": fallback_ratio_last_fit,
            "verdict": verdict,
        },
        "devices": devices,
    }


@app.get("/api/diagnostics/parasitic_fit_windows")
def api_diagnostics_parasitic_fit_windows(device_sn: str | None = None,
                                            hours: int = 14 * 24):
    """Walk the windows that fit_drain_model uses and emit per-window
    diagnostics. Surfaces the actual data behind the parasitic_w fit
    so we can verify whether system_soc is correctly tracking energy
    drain or if main_soc and system_soc diverge due to pack-rebalance
    lag.

    For each clean-discharge bucket pair (no solar, no AC, ≥pp gate),
    returns:
      - main_soc start/end + drop
      - system_soc start/end + drop (if available)
      - output_wh sum (load energy)
      - dt_h
      - observed_drain_w_main (= main drop × system_capacity / dt) —
        the OLD biased calc, still useful for diagnosis
      - observed_drain_w_system (= system drop × system_capacity / dt) —
        the CURRENT correct calc
      - implied_parasitic_main / _system (drain - load × 1.10 each way)

    If main and system diverge significantly (e.g. main drops 3pp/h
    but system only drops 0.5pp/h), pack rebalancing is lagging and
    the true mid-window drain is in between.
    """
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    hours = max(1, min(int(hours), 30 * 24))
    main_wh, pack_wh = _capacity_hints(device_sn)
    rows = state.energy.history(
        device_sn, hours=hours, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
    )
    rows = sorted(
        (r for r in rows if r.get("ts") is not None), key=lambda r: r["ts"],
    )

    SOLAR_NOISE_WH = 50.0
    AC_NOISE_WH = 50.0
    MIN_OUT_W = 50.0
    # Resolve the device's actual model_code so we use the right
    # system capacity. Passing None defaulted to the 1500-class
    # 18144 Wh capacity and made every drain calc 1.667× too low.
    cloud = state.last_cloud_meta or {}
    model_code = None
    for d in (cloud.get("devices") or []):
        if str(d.get("device_sn")) == str(device_sn):
            mc = d.get("model_code")
            model_code = int(mc) if mc is not None else None
            break
    capacity = _total_capacity_wh(device_sn, model_code)
    overhead = forecaster.DEFAULT_INVERTER_OVERHEAD_PCT

    windows: list[dict[str, Any]] = []
    for i in range(len(rows) - 1):
        a, b = rows[i], rows[i + 1]
        if (a.get("solar_wh") or 0) > SOLAR_NOISE_WH:
            continue
        if (a.get("ac_input_wh") or 0) > AC_NOISE_WH:
            continue
        dt_h = (b["ts"] - a["ts"]) / 3600.0
        if dt_h < 0.5 or dt_h > 6.0:
            continue
        out_wh = a.get("output_wh") or 0
        if out_wh / max(dt_h, 1e-6) < MIN_OUT_W:
            continue
        main_a = a.get("battery_pct")
        main_b = b.get("battery_pct")
        sys_a = a.get("system_soc")
        sys_b = b.get("system_soc")
        if main_a is None or main_b is None:
            continue

        main_drop = float(main_a) - float(main_b)
        observed_drain_main = (main_drop * capacity / 100.0 / dt_h
                                if main_drop > 0 else None)
        observed_drain_sys = None
        sys_drop = None
        if sys_a is not None and sys_b is not None:
            sys_drop = float(sys_a) - float(sys_b)
            if sys_drop > 0:
                observed_drain_sys = sys_drop * capacity / 100.0 / dt_h

        load_w = out_wh / dt_h
        implied_parasitic_main = (
            observed_drain_main - load_w * (1 + overhead)
            if observed_drain_main is not None else None
        )
        implied_parasitic_sys = (
            observed_drain_sys - load_w * (1 + overhead)
            if observed_drain_sys is not None else None
        )

        windows.append({
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                     time.gmtime(int(a["ts"]))),
            "dt_h": round(dt_h, 2),
            "main_soc_a": main_a,
            "main_soc_b": main_b,
            "main_drop_pp": round(main_drop, 2),
            "system_soc_a": (round(sys_a, 2) if sys_a is not None else None),
            "system_soc_b": (round(sys_b, 2) if sys_b is not None else None),
            "system_drop_pp": (round(sys_drop, 2) if sys_drop is not None else None),
            "load_w": round(load_w, 1),
            "observed_drain_w_main": (round(observed_drain_main, 1)
                                       if observed_drain_main is not None else None),
            "observed_drain_w_system": (round(observed_drain_sys, 1)
                                         if observed_drain_sys is not None else None),
            "implied_parasitic_w_main": (round(implied_parasitic_main, 1)
                                          if implied_parasitic_main is not None else None),
            "implied_parasitic_w_system": (round(implied_parasitic_sys, 1)
                                            if implied_parasitic_sys is not None else None),
        })

    # Summary stats — median implied parasitic each way + sample count.
    def _median(vals: list[float]) -> float | None:
        if not vals:
            return None
        s = sorted(vals)
        return round(s[len(s) // 2], 1)

    implied_main = [w["implied_parasitic_w_main"] for w in windows
                    if w["implied_parasitic_w_main"] is not None]
    implied_sys = [w["implied_parasitic_w_system"] for w in windows
                   if w["implied_parasitic_w_system"] is not None]

    # Also expose the multi-hour clean-discharge runs that
    # fit_drain_model's narrow-load fallback uses. These are the
    # actual inputs to the fit when load distribution is narrow
    # (which it is on this device). Surface each run's dt_h plus the
    # dt²-weighted median so the user can see the headline number the
    # fit actually produces (matching what server-side surfaces).
    # Mirror fit_drain_model's strict system_soc requirement: when ANY
    # row in history has pack data, treat the device as multi-pack and
    # exclude windows that fall back to battery_pct (main-pack only).
    # Without this strict mode, the diag would show a different pool
    # than the actual fit uses and obscure the source of bias.
    require_system_soc = any(forecaster._row_has_system_soc(r) for r in rows)
    run_triples = forecaster._clean_discharge_runs(
        rows, capacity, require_system_soc=require_system_soc,
    )
    runs_detail = []
    weighted_pairs: list[tuple[float, float]] = []
    for load_w, drain_w, dt_h in run_triples:
        implied = drain_w - load_w * (1 + overhead)
        runs_detail.append({
            "dt_h": round(dt_h, 2),
            "load_w": round(load_w, 1),
            "drain_w": round(drain_w, 1),
            "implied_parasitic_w": round(implied, 1),
        })
        weighted_pairs.append((implied, dt_h * dt_h))
    runs_implied = [r["implied_parasitic_w"] for r in runs_detail]
    weighted_median = forecaster._length_weighted_median(weighted_pairs)

    return {
        "device_sn": device_sn,
        "hours": hours,
        "capacity_wh": capacity,
        "overhead_pct_assumed": overhead,
        "n_windows": len(windows),
        "median_implied_parasitic_w_main": _median(implied_main),
        "median_implied_parasitic_w_system": _median(implied_sys),
        "n_runs": len(runs_detail),
        "median_implied_parasitic_w_runs": _median(runs_implied),
        "weighted_median_implied_parasitic_w_runs": (
            round(weighted_median, 1) if weighted_median is not None else None
        ),
        "runs": runs_detail,
        "windows": windows,
    }


@app.get("/api/daily_summary")
def api_daily_summary(device_sn: str | None = None, days: int = 7):
    """Daily estimates grouped by the date the overnight period starts.

    Legacy predicted_* fields remain rolling estimates. sunset_forecast_*
    fields hold the immutable sunrise prediction, capture time, target and
    matching actual/error. Historical or missed originals remain null.
    cutoff_ts distinguishes forecaster versions; sunrise accuracy filters
    on sunset_forecast_made_at, not the rolling predictions_made_at.
    """
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "rows": [],
                "cutoff_ts": FORECASTER_BREAKING_CHANGE_TS}
    days = max(1, min(int(days), 90))
    return {"device_sn": device_sn, "days": days,
            "cutoff_ts": FORECASTER_BREAKING_CHANGE_TS,
            "rows": state.energy.list_daily_summary(device_sn, days=days)}


def _smart_charge_rule_conflicts(cfg: dict, device_sn: str | None) -> list[dict]:
    """Battery rules that target the same plug smart-charge controls.
    Surfaced on every smart-charge config GET/POST so the UI can show a
    warning when mode is set to "active" and a rule could fight the
    controller (e.g. "<20% turn ON" would re-enable the plug right after
    smart-charge turns it OFF, draining the budget). Empty list when no
    plug is configured or no rule matches."""
    return automation.find_conflicting_rules(
        state.automation.list_rules(),
        smart_charge_kasa_host=cfg.get("kasa_device_host"),
        smart_charge_device_sn=device_sn,
    )


@app.get("/api/smart_charge/config")
def api_smart_charge_get(device_sn: str | None = None):
    """Per-device smart-charge config. Defaults to the active device
    when device_sn is omitted. Kasa devices are fetched separately via
    /api/kasa/saved so the UI can filter by Jackery assignment.

    `conflicting_rules` lists enabled battery-driven rules that target
    the same Kasa plug as smart-charge. The UI shows a warning when
    mode is `active` and this list is non-empty, with a one-click
    "Disable" prompt that hits POST /api/automation/rules/disable."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    cfg = smart_charge.get_config(device_sn)
    if device_sn and not _is_home_device(device_sn):
        cfg = {**cfg, "max_charge_w": _learned_charge_rate(device_sn)["value"]}
    return {
        "device_sn": device_sn,
        "config": cfg,
        "conflicting_rules": _smart_charge_rule_conflicts(cfg, device_sn),
        "full_charge": _full_charge_public(device_sn, when_off=True),
    }


def _full_charge_public(device_sn: str | None, *, when_off: bool = False) -> dict | None:
    """The full-charge status for a page, or None where it does not apply:
    while the setting is off only the grid-charging form asks (`when_off`),
    for its line ("Last full charge: ..." / "due as soon as this is on")."""
    if not device_sn or _is_home_device(device_sn):
        return None
    try:
        if not when_off and not _full_charge_setting_on(device_sn):
            return None
        return full_charge.public(_full_charge_status(device_sn))
    except Exception as error:
        log.debug("full charge status unavailable for %s: %s", device_sn, error)
        return None


@app.post("/api/smart_charge/config")
async def api_smart_charge_set(req: Request, device_sn: str | None = None):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(status_code=400,
                            detail="no active device — pass device_sn explicitly")
    if isinstance(body, dict):
        if "ac_input_excludes_load" in body and not isinstance(body["ac_input_excludes_load"], bool):
            raise HTTPException(400, "AC metering setting must be true or false")
        if "ac_supply_limit_w" in body and body["ac_supply_limit_w"] is not None:
            limit = body["ac_supply_limit_w"]
            if (isinstance(limit, bool) or not isinstance(limit, (int, float))
                    or not isfinite(limit) or not 50 <= limit <= 20000):
                raise HTTPException(400, "AC supply limit must be between 50 and 20,000 watts")
        if "reserve_soc_pct" in body:
            reserve = body["reserve_soc_pct"]
            if (isinstance(reserve, bool) or not isinstance(reserve, (int, float))
                    or not isfinite(reserve) or not 0 <= reserve <= 95):
                raise HTTPException(400, "Minimum system SOC reserve must be between 0 and 95 percent")
        for key in ("lg_interlock_enabled", "lg_manual_hold"):
            if key in body and not isinstance(body[key], bool):
                raise HTTPException(400, "LG protection flags must be true or false")
        if "full_charge_enabled" in body and not isinstance(body["full_charge_enabled"], bool):
            raise HTTPException(400, "Charge to 100% regularly must be true or false")
        if ("full_charge_every_months" in body
                and not smart_charge.valid_full_charge_months(body["full_charge_every_months"])):
            raise HTTPException(400, "Full charge every must be a whole number of months from 1 to 12")
        if "lg_device_ids" in body and (not isinstance(body["lg_device_ids"], list)
                or len(body["lg_device_ids"]) > 32
                or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value)
                       for value in body["lg_device_ids"])):
            raise HTTPException(400, "Select valid LG appliance IDs (maximum 32)")
    if isinstance(body, dict) and (body.get("mode") not in (None, "off") or body.get("lg_interlock_enabled")):
        _require_portable_device(device_sn)
    if isinstance(body, dict) and body.get("lg_interlock_enabled") and not body.get("kasa_device_host"):
        raise HTTPException(400, "Select the Kasa plug controlling this Jackery's AC charging")
    if isinstance(body, dict):
        body = {key: value for key, value in body.items() if key != "max_charge_w"}
    before = smart_charge.get_config(device_sn)
    saved = smart_charge.set_config(body if isinstance(body, dict) else {},
                                    device_sn=device_sn)
    # The plan made under the old setting no longer says where the full
    # charge stands; the next tick (woken here) makes a new one.
    _FULL_CHARGE_PLANNED.pop(device_sn, None)
    try:
        await _full_charge_left_active(device_sn, before, saved)
    except Exception as error:
        # The run is then cleared by the next status (_full_charge_settle),
        # with the car waiting while the plug's last command was ON.
        log.warning("full charge: ending the run as smart charge left active mode failed: %s", error)
    state.smart_charge_wake.set()
    if not _is_home_device(device_sn):
        saved = {**saved, "max_charge_w": _learned_charge_rate(device_sn)["value"]}
    return {
        "device_sn": device_sn,
        "config": saved,
        "conflicting_rules": _smart_charge_rule_conflicts(saved, device_sn),
        # The first history scan reads up to 400 days: not on the event loop.
        "full_charge": await asyncio.to_thread(lambda: _full_charge_public(device_sn, when_off=True)),
    }


@app.get("/api/solar_charge/config")
def api_solar_charge_get(device_sn: str | None = None):
    """Per-device solar-charge config. Defaults to the active device
    when device_sn is omitted. Kasa devices are fetched separately via
    /api/kasa/saved so the UI can let the user pick which plug controls
    the downstream load."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    cfg = solar_charge.get_config(device_sn)
    return {"device_sn": device_sn, "config": cfg}


@app.post("/api/solar_charge/config")
async def api_solar_charge_set(req: Request, device_sn: str | None = None):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(status_code=400,
                            detail="no active device — pass device_sn explicitly")
    if isinstance(body, dict) and body.get("mode") not in (None, "off"):
        _require_portable_device(device_sn)
    saved = solar_charge.set_config(body if isinstance(body, dict) else {},
                                    device_sn=device_sn)
    return {"device_sn": device_sn, "config": saved}


@app.get("/api/solar_charge/status")
def api_solar_charge_status(device_sn: str | None = None):
    """Current solar-charge state for the dashboard card. Includes
    today's diverted energy and the last few decision-history rows."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "config": solar_charge.DEFAULT_CONFIG,
                "runtime": None, "diverted_wh_today": 0,
                "recent_decisions": []}
    cfg = solar_charge.get_config(device_sn)
    rs = solar_charge.get_runtime(device_sn)
    # Today's diverted energy: sum from start-of-local-day.
    tz_off = device_location.get_tz_offset() or 0
    now = int(time.time())
    local_now = now + tz_off
    local_midnight = local_now - (local_now % 86400)
    sod_ts = local_midnight - tz_off
    diverted_today = state.energy.solar_charge_diverted_wh_today(
        device_sn, sod_ts)
    recent = state.energy.list_solar_charge_decisions(
        device_sn=device_sn, limit=20)
    return {
        "device_sn": device_sn,
        "config": cfg,
        "runtime": {
            "plug_is_on": rs.plug_is_on,
            "last_toggle_ts": rs.last_toggle_ts,
        },
        "diverted_wh_today": diverted_today,
        "recent_decisions": recent,
        # Whether a full charge to 100% is what holds the car off.
        "full_charge": _full_charge_public(device_sn),
    }


@app.get("/api/solar_charge/history")
def api_solar_charge_history(device_sn: str | None = None,
                              limit: int = 200,
                              hours: int = 24):
    """Decision-log history for the solar-charge controller. Defaults to
    the last 24h, capped at `limit` rows."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "decisions": []}
    since_ts = int(time.time()) - max(1, int(hours)) * 3600
    rows = state.energy.list_solar_charge_decisions(
        device_sn=device_sn, limit=max(1, min(1000, int(limit))),
        since_ts=since_ts)
    return {"device_sn": device_sn, "decisions": rows}


@app.post("/api/solar_charge/evaluate_now")
async def api_solar_charge_evaluate_now(device_sn: str | None = None):
    """Manually trigger one solar-charge evaluation (no Kasa toggle —
    record=False). Returns the resulting Plan so the user can see what
    the controller would decide right now."""
    plan = await _solar_charge_evaluate(record=False, device_sn=device_sn)
    if plan is None:
        return {"device_sn": device_sn, "plan": None,
                "reason": "controller off or no active device"}
    return {"device_sn": device_sn, "plan": plan.to_dict()}


@app.post("/api/automation/rules/disable")
async def api_automation_rules_disable(req: Request):
    """Bulk-disable a list of automation rule IDs in one call. Body:
    {"rule_ids": ["abc123", "def456"]}. Returns the IDs that were
    actually disabled (skips ones that didn't exist or were already
    disabled). Used by the smart-charge conflict-resolution prompt so
    the user can disable N rules with one click instead of N round-
    trips."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON body")
    rule_ids = body.get("rule_ids") if isinstance(body, dict) else None
    if not isinstance(rule_ids, list):
        raise HTTPException(400, "rule_ids must be a list")
    disabled = state.automation.disable_many([str(r) for r in rule_ids])
    return {"ok": True, "disabled": disabled}


@app.get("/api/smart_charge/decision_details")
def api_smart_charge_decision_details(decided_at: int, device_sn: str | None = None):
    """Drill-down for a single smart-charge decision row. Returns the
    decision plus everything the controller saw at that moment:

      - The full decision dict (raw fields incl. deficit_kwh, window
        timestamps, sunrise_ts, cheapest_rate).
      - The forecast trace that was used (forecast_predictions for this
        device with made_at within ±10min of decided_at), so you can
        see hour-by-hour predicted SOC into the next day.
      - Weather observations from sunset through sunrise (GHI + cloud
        cover) — the inputs that drove the solar piece of the forecast.
      - Sample trace from sunset through "now" (or sunrise if past) —
        the actual SOC trajectory, for visual predicted-vs-actual.
      - Current resolved device parameters (capacity, idle_overhead,
        charge_efficiency, max_charge_w) — the values the simulator
        would have used for this run.

    Most data comes from existing tables; no fresh fits or RPCs.
    """
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    decision = state.energy.smart_charge_decision(device_sn, int(decided_at))
    if not decision:
        raise HTTPException(404, "decision not found")
    input_snapshot = state.energy.smart_charge_decision_inputs(device_sn, int(decided_at))

    # Forecast trace from the snapshot taken closest to (and at-or-
    # before) this decision. `record_forecast` floors made_at to the
    # hour, so the matching row is typically up to 1h earlier than
    # decided_at — we find that hour explicitly rather than a tight
    # symmetric window.
    forecast_trace: list[dict] = []
    forecast_made_at: int | None = None
    try:
        with state.energy._conn() as c:
            row = c.execute(
                """SELECT MAX(made_at) FROM forecast_predictions
                    WHERE device_sn = ? AND made_at <= ?""",
                (device_sn, int(decided_at)),
            ).fetchone()
            forecast_made_at = int(row[0]) if row and row[0] else None
            if forecast_made_at is not None:
                rows = c.execute(
                    """SELECT made_at, target, predicted_soc
                         FROM forecast_predictions
                        WHERE device_sn = ? AND made_at = ?
                          AND target >= ?
                        ORDER BY target
                        LIMIT 200""",
                    (device_sn, forecast_made_at, int(decided_at)),
                ).fetchall()
                forecast_trace = [
                    {"made_at": r[0], "target": r[1],
                     "predicted_soc": float(r[2])} for r in rows
                ]
    except Exception as e:
        log.debug("forecast trace lookup failed: %s", e)

    # Weather sunset→sunrise. Pull a 24h window starting at decided_at
    # to keep the query simple; the UI filters to the sunset/sunrise
    # band visually.
    weather_obs: list[dict] = []
    try:
        for w in state.energy.list_weather_observations(
            since_ts=decided_at - 3600, limit=72,
        ):
            if w.get("ts", 0) > decided_at + 24 * 3600:
                continue
            weather_obs.append(w)
    except Exception as e:
        log.debug("weather lookup failed: %s", e)

    # New ticks keep exact inputs independently of the hourly prediction
    # table. Legacy rows retain the approximate historical lookup above.
    if input_snapshot is not None:
        forecast_made_at = int(input_snapshot.get("captured_at") or decided_at)
        forecast_trace = [{"made_at": forecast_made_at, "target": h["ts"],
                           "predicted_soc": h.get("predicted_soc")}
                          for h in input_snapshot.get("baseline_forecast") or []]
        weather_obs = (input_snapshot.get("weather") or {}).get("hourly") or []

    # Actual SOC trajectory from decided_at through now (or sunrise+1h
    # if past, so the user can see the actual sunrise SOC alongside
    # the predicted one). Use the existing history() helper at 10-min
    # resolution since the bucket aggregator runs at minute-level.
    samples_trace: list[dict] = []
    try:
        sunrise_ts = int(decision.get("sunrise_ts") or 0)
        end_ts = min(int(time.time()),
                     sunrise_ts + 3600 if sunrise_ts else int(time.time()))
        hours = max(1, (end_ts - decided_at) // 3600 + 1)
        all_history = state.energy.history(device_sn, hours=hours, bucket_s=600)
        samples_trace = [
            {"ts": r["ts"], "soc": r.get("battery_pct"),
             "input_w": r.get("input_w"), "output_w": r.get("output_w"),
             "solar_w": r.get("solar_w")}
            for r in all_history
            if r.get("ts", 0) >= decided_at and r.get("ts", 0) <= end_ts
        ]
    except Exception as e:
        log.debug("samples trace lookup failed: %s", e)

    # Resolved device params (current values — useful for "is the
    # simulator using something reasonable now?"). Same shape as
    # /api/devices/params.
    resolved_params = []
    for k, meta in energy_db.DEVICE_PARAM_KEYS.items():
        try:
            r = resolve_device_param(device_sn, k)
            resolved_params.append({"key": k, **meta, **r})
        except Exception:
            continue

    return {
        "device_sn": device_sn,
        "decision": decision,
        "forecast_trace": forecast_trace,
        "forecast_made_at": forecast_made_at,
        "weather": weather_obs,
        "samples_trace": samples_trace,
        "resolved_params": resolved_params,
        "input_snapshot": input_snapshot,
        "inputs_saved": input_snapshot is not None,
    }


@app.get("/api/smart_charge/status")
def api_smart_charge_status(device_sn: str | None = None):
    """Latest decision + recent history + observed AC charging rate for
    the UI status panel. History pulls from the persisted log in
    energy_db so it survives container restarts.

    The planner and UI share the automatic sustained-minute charge rate.
    `charge_rate` includes the 1,000 W learning fallback and provenance;
    legacy observed fields remain nullable until a stable fit exists."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    history: list[dict] = []
    rate = None
    if device_sn:
        history = state.energy.list_smart_charge_decisions(device_sn, limit=50)
        if not _is_home_device(device_sn):
            rate = _learned_charge_rate(device_sn)
    config = smart_charge.get_config(device_sn)
    if rate:
        config = {**config, "max_charge_w": rate["value"]}
    return {"device_sn": device_sn,
            "config": config,
            "charge_rate": ({key: value for key, value in rate.items() if key != "samples"} if rate else None),
            "observed_max_charge_w": rate["value"] if rate and rate["source"] == "fit" else None,
            "observed_max_charge_n": rate["n_samples"] if rate else 0,
            "history": history}


_forecast_health_cache: dict[str, tuple[float, dict]] = {}
FORECAST_HEALTH_TTL_S = 1800


def _forecast_health(device_sn: str, now: float | None = None) -> dict:
    """Recent morning forecasts against what the battery then did (cached)."""
    now = time.time() if now is None else now
    cached = _forecast_health_cache.get(device_sn)
    if cached and now - cached[0] < FORECAST_HEALTH_TTL_S:
        return cached[1]
    tz_off = int(device_location.get_tz_offset() or 0)
    today = int((now + tz_off) // 86400) * 86400 - tz_off
    lookback = forecast_drift.WINDOW_DAYS + 3
    main_wh, pack_wh = _capacity_hints(device_sn)
    rows = state.energy.history(
        device_sn, hours=(lookback + 1) * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh)
    hours_by_ts = {row["ts"]: row for row in rows}

    def soc_at(ts: int) -> float | None:
        row = hours_by_ts.get(ts)
        if row is None:
            return None
        return row.get("system_soc", row.get("battery_pct"))

    days = []
    for back in range(lookback, 0, -1):
        start = today - back * 86400 + forecast_drift.START_HOUR * 3600
        if start + forecast_drift.NEXT_CHECK_H * 3600 > now - 3600:
            continue
        with state.energy._conn() as connection:
            row = connection.execute(
                """SELECT decided_at, current_soc_pct FROM smart_charge_decisions
                   WHERE device_sn=? AND decided_at>=? AND decided_at<? AND input_snapshot_json IS NOT NULL
                   ORDER BY decided_at LIMIT 1""", (device_sn, start, start + 1800)).fetchone()
        if not row or row["current_soc_pct"] is None:
            continue
        snapshot = state.energy.smart_charge_decision_inputs(device_sn, row["decided_at"])
        if not snapshot or not snapshot.get("baseline_forecast"):
            continue
        if "model_correction" not in (snapshot.get("model") or {}):
            continue            # made before the forecast corrected itself; not this model's error
        day = forecast_drift.day_error(
            snapshot, made_at=row["decided_at"], start_ts=start, start_soc=row["current_soc_pct"],
            hours=rows, soc_at=soc_at, car_load_w=_car_load_w(device_sn))
        if day:
            days.append(day)
    health = forecast_drift.assess(days)
    _forecast_health_cache[device_sn] = (now, health)
    return health


@app.get("/api/forecast/health")
def api_forecast_health(device_sn: str | None = None):
    """Whether recent morning forecasts have stayed off, and the likely cause."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    _require_portable_device(device_sn)
    return _forecast_health(device_sn)


@app.get("/api/v2/overview")
def api_v2_overview(device_sn: str | None = None):
    """Everything the V2 dashboard needs to explain the charging plan in
    plain language: status headline, next charge, rate bands, laundry
    hold, today's grid cost by rate and the last day's activity. Built
    from the latest saved decision; computes no new plan."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    _require_portable_device(device_sn)
    now = time.time()
    # The list shows a day; the rows reach a day further back so that a charge
    # or hold already under way at the start of that day keeps its real start.
    rows = state.energy.list_smart_charge_decisions(
        device_sn, limit=4000, since_ts=int(now) - 48 * 3600)
    for row in rows:
        # A hold by the "Hold charging now" switch is not a laundry hold; a
        # saved decision keeps nothing of its hold but the reason.
        row["manual_hold"] = lg_thinq.is_manual_hold_reason(row.get("reason"))
    decision = rows[0] if rows else None
    snapshot = (state.energy.smart_charge_decision_inputs(device_sn, decision["decided_at"])
                if decision else None)
    tz_off = int((snapshot or {}).get("tz_offset_seconds")
                 or device_location.get_tz_offset() or 0)
    day_start = int((now + tz_off) // 86400) * 86400 - tz_off
    hourly = state.energy.history(
        device_sn, hours=int((now - day_start) // 3600) + 1, bucket_s=3600)
    try:
        aliases = {d.get("device_id"): d.get("alias") or ""
                   for d in lg_thinq.monitor.public_status().get("devices") or []}
    except Exception:
        aliases = {}
    overview = ui_overview.build_overview(
        now=now, device_sn=device_sn, decision=decision, snapshot=snapshot,
        config=smart_charge.get_config(device_sn), cost_plan=cost_module.get_plan(),
        tz_offset_seconds=tz_off, decision_rows=list(reversed(rows)),
        hourly_rows=hourly, day_start=day_start, appliance_aliases=aliases,
        activity_since=now - 24 * 3600,
        full_charge=_full_charge_public(device_sn),
        full_charge_events=_full_charge_events(device_sn, now),
        data_stuck=_shown_stuck(device_sn))
    # Lets an open page notice a deploy and reload itself.
    return {**overview, "ui_build": ui_build()}


@app.get("/api/app/summary")
def api_app_summary():
    """Compact status for the iOS app's widgets and Siri answers: battery,
    live power and the same plain-language headline the dashboard shows.
    Small on purpose, because a widget gets little time and data to refresh."""
    status = serialize_status()
    t = status.get("telemetry") or {}
    device = status.get("device") or {}
    sn = device.get("device_sn")
    soc = t.get("system_soc_pct")
    if soc is None:
        soc = t.get("battery_percent")
    summary = {
        "now": time.time(),
        "device_sn": sn,
        "device_name": device.get("name"),
        "connection": status.get("connection_status"),
        "last_update_ts": status.get("last_update_ts"),
        "battery": {
            "soc_pct": soc,
            "time_remaining_h": t.get("time_remaining_h"),
            "time_to_full_h": t.get("time_to_full_h"),
        },
        "power": {
            "solar_w": t.get("solar_input_w"),
            "grid_w": t.get("grid_w", t.get("ac_input_w")),
            "input_w": t.get("input_power_w"),
            "output_w": t.get("output_power_w"),
        },
        "headline": None,
        "charging_now": False,
        "next_charge_ts": None,
        "until_ts": None,
        "reserve_pct": None,
    }
    try:
        overview = api_v2_overview(sn)
    except HTTPException:
        return summary
    blocks = overview["plan"]["blocks"]
    upcoming = [b["start"] for b in blocks if b["start"] > summary["now"]]
    # When the current state is due to end: this charging block, or the laundry hold.
    until = None
    if overview["headline"]["state"] == "hold":
        until = overview["laundry"]["charge_not_before_ts"]
    elif overview["plan"]["charging_now"]:
        until = overview["plan"]["charging_until_ts"]
    summary.update(
        until_ts=until,
        headline=overview["headline"],
        charging_now=overview["plan"]["charging_now"],
        next_charge_ts=min(upcoming) if upcoming else None,
        reserve_pct=overview["battery"]["reserve_pct"])
    return summary


ALERTS_INTERVAL_S = 60
_alerts_state: dict[str, Any] | None = None


def _alerts_memory() -> dict[str, Any]:
    global _alerts_state
    if _alerts_state is None:
        _alerts_state = alerts.load_state()
    return _alerts_state


def _forecast_health_for_alerts() -> dict | None:
    sn = state.device.device_sn if state.device else None
    if not sn or _is_home_device(sn):
        return None
    try:
        return _forecast_health(sn)
    except Exception as error:
        log.debug("forecast health unavailable: %s", error)
        return None


def _alert_facts(summary: dict[str, Any]) -> dict[str, Any]:
    """What the alert rules look at, gathered from the same sources the
    dashboard shows so an alert never disagrees with the screen."""
    headline = summary.get("headline") or {}
    runs = backup.get_status().get("runs") or []
    # A run skipped because no destination is set up is not a failure.
    last_run = next((r for r in runs if not r.get("skipped_reason")), None)
    return {
        "soc_pct": summary["battery"]["soc_pct"],
        "headline": headline,
        "connection": summary.get("connection"),
        "laundry": {"blocked": headline.get("state") == "hold"},
        "watchdog": serialize_status().get("inverter_watchdog"),
        "backup_last_run": last_run,
        "forecast_health": _forecast_health_for_alerts(),
        "full_charge": _full_charge_for_alerts(summary),
    }


FULL_CHARGE_DONE_ALERT_S = 12 * 3600
# An ended full charge keeps the car held until the grid plug confirms OFF
# (protective: the plug may really be on). Past this, say so.
FULL_CHARGE_PLUG_STUCK_S = 30 * 60


def _full_charge_alerts_wanted(device_sn: str | None) -> bool:
    try:
        return bool(device_sn) and smart_charge.get_config(device_sn)["full_charge_enabled"]
    except Exception:
        return False


def _full_charge_for_alerts(summary: dict[str, Any]) -> dict | None:
    """The full-charge status with `done_ts` set while a finished full charge
    is recent enough to report; None while the setting is off (then there is
    nothing to report, and no history scan on the event loop)."""
    if not _full_charge_alerts_wanted(summary.get("device_sn")):
        return None
    status = _full_charge_public(summary.get("device_sn"))
    if not status:
        return None
    done = status.get("completed_ts")
    recent = done is not None and 0 <= time.time() - done < FULL_CHARGE_DONE_ALERT_S
    return {**status, "done_ts": done if recent and status.get("enabled") else None,
            "plug_stuck_ts": _full_charge_plug_stuck_ts(summary.get("device_sn"), status)}


def _full_charge_plug_stuck_ts(device_sn: str | None, status: dict) -> float | None:
    """When the first unconfirmed OFF was sent for a full charge that has
    ended (full, given up, or handed to the planner, whose OFF it then is),
    once that is FULL_CHARGE_PLUG_STUCK_S ago; None otherwise.

    A run of the full charge's own that ended with no OFF sent yet (ticks
    that skip control send none) counts from its end: the give-up, or the
    full moment. A handed-over run counts only from an unconfirmed OFF (the
    planner may still be charging). A run ended as grid charging left
    automatic mode counts from the OFF it was sent then, which nothing
    repeats (`plug_off_unconfirmed_ts`)."""
    if not device_sn or not status.get("stopping"):
        return None
    entry = full_charge.load_state(device_sn)
    run = entry["run"]
    if status.get("plug_off_unconfirmed") and entry["plug_off_unconfirmed_ts"] is not None:
        since = entry["plug_off_unconfirmed_ts"]
    else:
        since = full_charge.off_pending_since(run)
        if since is None and run is not None and not full_charge.handed_over(run):
            if full_charge.gave_up(run):
                since = run.get("failed_ts")
            else:
                completed = status.get("completed_ts")
                since = completed if completed is not None and completed >= float(run["started_ts"]) else None
    return since if since is not None and time.time() - since >= FULL_CHARGE_PLUG_STUCK_S else None


# Passes a Live Activity restart is tried on before it waits for the phone.
LIVE_RESTART_TRIES = 3


async def _live_activity_tick(memory: dict[str, Any], config: dict[str, Any],
                              summary: dict[str, Any], now: float) -> str | None:
    """Start, refresh or end the charging Live Activity on the phone."""
    wanted = config["enabled"] and config["live_activity"] and apns.is_configured()
    content = alerts.live_content(summary, solar=config["live_solar"]) if wanted else None
    # A phone that lost its card (an app update removes it) asked for it
    # back. A start Apple didn't take is tried again on the next passes,
    # LIVE_RESTART_TRIES in all (a dead token is dropped by the try, so the
    # next one goes to a newer token, if the phone has sent one). With no
    # phone left to try, the phone's next start token asks again.
    restart = memory["live"].pop("restart", None)
    if restart and content is not None and memory["live"] and "ended_ts" not in memory["live"]:
        headline = summary.get("headline") or {}
        error = await apns.live_start(content, device_name=summary.get("device_name"), only_missing=True,
                                      alert=(content["status"], headline.get("title") or ""), now=now)
        if error:
            log.info("live activity restart not delivered: %s", error)
            left = int(restart) - 1
            if error != apns.NO_PHONE and left > 0:
                memory["live"]["restart"] = left
    if not wanted and memory["live"]:
        memory["live"].clear()              # switched off: no lingering
        action = "end"
    else:
        action = alerts.live_step(memory["live"], content, now)
    error = None
    if action in ("start", "resume", "rotate"):
        headline = summary.get("headline") or {}
        start = {"device_name": summary.get("device_name"), "now": now,
                 "alert": (content["status"], headline.get("title") or "")}
        if action == "rotate":
            await apns.live_end(content, now=now)       # the old card leaves at once
        if action in ("start", "rotate"):
            error = await apns.live_start(content, **start)
            if error:
                memory["live"].clear()      # nothing started: try again next pass
        else:
            # The finished card is still showing: carry on with it. A phone
            # whose card was swiped away meanwhile gets a new one.
            error = await apns.live_update(content, now=now)
            missing = await apns.live_start(content, only_missing=True, **start)
            error = error and missing       # either one reaching a phone will do
    elif action == "update":
        error = await apns.live_update(content, now=now)
        if error:
            # The card still shows what it showed: send this again next
            # pass instead of counting it as what the phone has.
            memory["live"]["pushed_ts"] = now - alerts.LIVE_REFRESH_S
    elif action == "finish":
        error = await apns.live_update(alerts.live_content(summary, final=True), now=now)
    elif action == "end":
        error = await apns.live_end(alerts.live_content(summary, final=True), now=now)
    if error:
        log.info("live activity %s not delivered: %s", action, error)
    return action


async def _daily_summary(summary: dict[str, Any], now: float, tz_off: int) -> alerts.Alert:
    """The morning summary: battery level, today's solar forecast and what
    yesterday's grid power cost. Each part is left out if it cannot be had."""
    sn = summary.get("device_sn")
    day_start = int((now + tz_off) // 86400) * 86400 - tz_off
    solar_kwh = grid = None
    try:
        forecast = await _build_and_record_forecast(sn)
        # Each forecast row is stamped with the end of the interval it covers.
        solar_kwh = sum((r.get("solar_w") or 0) * (r.get("duration_h") or 0) / 1000
                        for r in forecast.get("forecast") or []
                        if day_start < (r.get("ts") or 0) <= day_start + 86400)
    except Exception as error:
        log.debug("daily summary: no solar forecast: %s", error)
    try:
        hourly = state.energy.history(sn, hours=int((now - day_start) // 3600) + 26, bucket_s=3600)
        yesterday = [r for r in hourly if day_start - 86400 <= (r.get("ts") or 0) < day_start]
        grid = ui_overview.grid_today(cost_module.get_plan(), yesterday, day_start - 86400, tz_off)
    except Exception as error:
        log.debug("daily summary: no grid cost: %s", error)
    return alerts.daily_summary_alert(soc_pct=summary["battery"]["soc_pct"], solar_today_kwh=solar_kwh,
                                      grid_yesterday=grid)


async def _alerts_tick(now: float | None = None) -> list[alerts.Alert]:
    """One pass: work out which alerts just became true and send them,
    then bring the Live Activity up to date."""
    now = time.time() if now is None else now
    memory = _alerts_memory()
    config = alerts.get_config()
    before = json.dumps([memory[k] for k in ("memory", "live", "widgets", "daily")], sort_keys=True)
    # The summary reaches the full-charge history (the first scan after a
    # restart reads up to 400 days): not on the event loop.
    summary = await asyncio.to_thread(api_app_summary)
    to_send: list[alerts.Alert] = []
    if config["enabled"]:
        current = alerts.conditions(_alert_facts(summary), config, alerts.active_rules(memory["memory"]))
        to_send = alerts.step(memory["memory"], current, now)
        for alert in to_send:
            error = await apns.send_alert(alert.title, alert.message, priority=alert.priority,
                                          rule=alert.rule, page=alert.page)
            if error:
                log.warning("alert %s not delivered: %s", alert.rule, error)
                alerts.undelivered(memory["memory"], alert)   # try again next pass
            alerts.record(memory, alert, now, error)
        tz_off = int(device_location.get_tz_offset() or 0)
        if alerts.daily_summary_due(memory["daily"], config, now, tz_off):
            alert = await _daily_summary(summary, now, tz_off)
            error = await apns.send_alert(alert.title, alert.message, rule=alert.rule, page=alert.page)
            alerts.record(memory, alert, now, error)
            to_send = [*to_send, alert]
    else:
        memory["memory"].clear()
        memory["daily"].clear()
    await _live_activity_tick(memory, config, summary, now)
    # Widgets show the status whether or not notifications are on.
    if apns.is_configured() and summary.get("headline") and alerts.widget_step(memory["widgets"], summary, now):
        error = await apns.reload_widgets()
        if error:
            log.debug("widget refresh not delivered: %s", error)
    if to_send or json.dumps([memory[k] for k in ("memory", "live", "widgets", "daily")], sort_keys=True) != before:
        alerts.save_state(memory)
    return to_send


async def alerts_loop() -> None:
    while True:
        await asyncio.sleep(ALERTS_INTERVAL_S)
        try:
            await _alerts_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("alerts tick failed")


@app.get("/api/alerts")
def api_alerts():
    """Alert settings, the list of rules with their labels, the phones
    that receive them and the most recent alerts sent."""
    return {
        "config": alerts.get_config(),
        "rules": [{"name": name, "label": label} for name, (label, _) in alerts.RULES.items()],
        "push": apns.public_status(),
        "recent": _alerts_memory()["recent"],
    }


@app.post("/api/alerts/config")
def api_alerts_config(body: dict):
    try:
        return {"ok": True, "config": alerts.set_config(body or {})}
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@app.post("/api/alerts/test")
async def api_alerts_test():
    """Send a test notification to every registered phone."""
    error = await apns.send_alert(
        "Test notification from Jackery monitor", "If you can read this, notifications are working.", rule="test")
    return {"ok": error is None, "error": error}


@app.post("/api/alerts/push_key")
def api_alerts_push_key(body: dict):
    """Store the Apple push key (.p8) with its Team ID, Key ID and the
    app's bundle ID. The key is encrypted at rest and never returned."""
    body = body or {}
    try:
        apns.save_key(body.get("team_id"), body.get("key_id"), body.get("bundle_id"), body.get("key_pem"))
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    # Whether Apple takes it for production: asked now, not at the next round.
    notices = getattr(state, "update_notices", None)
    if notices is not None:
        notices.key_changed()
    return {"ok": True, "push": apns.public_status()}


@app.delete("/api/alerts/push_key")
def api_alerts_push_key_delete():
    apns.remove_key()
    return {"ok": True, "push": apns.public_status()}


@app.post("/api/app/devices")
def api_app_devices_register(body: dict):
    """The iOS app registers itself and its push tokens here after
    sign-in, and again whenever Apple hands it a new token."""
    body = body or {}
    before = apns.devices().get(str(body.get("install_id") or ""), {})
    try:
        device = apns.register_device(body.get("install_id"), body)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    if body.get("activity_gone"):
        log.info("app reports its lock-screen card gone (%s); activities: %s",
                 body.get("activity_gone"), body.get("activities"))
    # The app starts up and finds no card although one should be showing:
    # an app update removed it. Bring it back on the next pass, unless the
    # owner swiped this session's card away. Also when a new push-to-start
    # token arrives for a phone with no card: the start tried before it may
    # have gone to the old one (after a move to the other push service).
    live = _alerts_memory()["live"]
    fresh_start = (bool(device.get("start_token")) and device.get("start_token") != before.get("start_token")
                   and not device.get("activity_token"))
    if ((body.get("activity_gone") == "launch" or fresh_start) and live
            and (device.get("activity_dismissed_ts") or 0) < live.get("started_ts", 0)):
        live["restart"] = LIVE_RESTART_TRIES
    return {"ok": True}


@app.post("/api/app/token")
def api_app_token(body: dict, request: Request):
    """Give the iOS app its own long-lived token for /api/app/*. Asked for
    once, while signed in through the browser; the token cannot be used
    to mint another."""
    if getattr(request.state, "auth", None) == "app_token":
        raise HTTPException(403, "Sign in to get a new token")
    try:
        return {"token": apns.issue_api_token((body or {}).get("install_id"))}
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@app.delete("/api/app/devices/{install_id}")
def api_app_devices_remove(install_id: str):
    if not apns.remove_device(install_id):
        raise HTTPException(404, "No such phone")
    return {"ok": True, "push": apns.public_status()}


@app.get("/api/smart_charge/analytics")
def api_smart_charge_analytics(device_sn: str | None = None, days: int = 14):
    """Predicted-vs-actual sunrise SOC pairs for the last N days. Joins
    every decision row whose sunrise_ts is in the past with the actual
    last_battery_pct from the samples table at that moment."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "samples": []}
    days = max(1, min(int(days), 90))
    samples = state.energy.smart_charge_analytics(device_sn, days=days)
    summary = {"n": len(samples), "target_hit_rate": None, "mae_pp": None}
    if samples:
        hits = sum(1 for s in samples if s.get("target_hit"))
        errors = [abs(s["prediction_error_pp"]) for s in samples
                  if s.get("prediction_error_pp") is not None]
        summary["target_hit_rate"] = round(hits / len(samples), 3)
        if errors:
            summary["mae_pp"] = round(sum(errors) / len(errors), 2)
    return {"device_sn": device_sn, "days": days,
            "summary": summary, "samples": samples}


@app.get("/api/smart_charge/backtest")
def api_smart_charge_backtest(
    device_sn: str | None = None,
    days: int = 7,
    target_override: float | None = None,
    limit: int = 1000,
):
    """Replay recorded smart-charge decisions through the *current*
    compute_plan, so behavior changes can be validated without waiting
    for fresh ticks to accumulate. Returns per-decision diff + a
    summary. `target_override` lets you stress-test discontinuous
    schedules by pushing target above the natural sunrise trough."""
    import backtest as bt
    if not device_sn and state.device:
        device_sn = state.device.device_sn
    if not device_sn:
        raise HTTPException(400, "device_sn required (no active device)")

    days = max(1, min(int(days), 30))
    since_ts = int(time.time()) - days * 86400
    decisions = state.energy.list_smart_charge_decisions(
        device_sn, limit=limit, since_ts=since_ts
    )
    if not decisions:
        return {
            "device_sn": device_sn, "days": days,
            "target_override": target_override,
            "summary": {"n": 0}, "results": [],
        }

    # History needs ~14d lookback for solar-coefficient + idle-overhead
    # fits at the OLDEST replay point, plus the days we're replaying.
    main_wh, pack_wh = _capacity_hints(device_sn)
    history = state.energy.history(
        device_sn, hours=(days + 14) * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
    )
    weather_obs = state.energy.list_weather_observations(
        since_ts=since_ts - 14 * 86400, limit=24 * (days + 14) + 72,
    )

    cfg_max_charge = _learned_charge_rate(device_sn)["value"]

    # Capacity + tz mirror what _smart_charge_evaluate would resolve.
    active_sn = state.device.device_sn if state.device else None
    if device_sn == active_sn:
        model_code = getattr(state.device, "model_code", None)
    else:
        cloud = state.last_cloud_meta or {}
        devs = (cloud.get("devices") or []) if isinstance(cloud, dict) else []
        meta = next((d for d in devs if str(d.get("device_sn")) == device_sn), {})
        model_code = meta.get("model_code")
    capacity = _total_capacity_wh(device_sn, model_code)
    loc = device_location.get() or {}
    tz_offset = int(loc.get("utc_offset_seconds") or 0)

    results = bt.replay_decisions(
        **_ac_metering_settings(device_sn),
        decisions=decisions,
        full_energy_history=history,
        weather_observations=weather_obs,
        capacity_wh=capacity,
        max_charge_w=cfg_max_charge,
        cost_plan=cost_module.get_plan(),
        tz_offset_seconds=tz_offset,
        target_override=target_override,
    )
    return {
        "device_sn": device_sn,
        "days": days,
        "target_override": target_override,
        "capacity_wh": capacity,
        "max_charge_w": cfg_max_charge,
        "tz_offset_seconds": tz_offset,
        "summary": bt.summarize(results),
        "results": results,
    }


@app.post("/api/smart_charge/evaluate_now")
async def api_smart_charge_evaluate_now(device_sn: str | None = None):
    """Compute a decision RIGHT NOW (no execution, no history write).
    Used by the UI's "Evaluate now" button to show what the controller
    would currently decide. Also returns narration when both
    claude_enabled is on AND a key is configured — lets the user verify
    the full pipeline without waiting for the next 5-min tick."""
    plan = await _smart_charge_evaluate(record=False, device_sn=device_sn)
    if not plan:
        return {"plan": None, "narration": None}
    narration = ""
    cfg_sn = device_sn or (state.device.device_sn if state.device else None)
    if cfg_sn:
        cfg = smart_charge.get_config(cfg_sn)
        if cfg.get("claude_enabled"):
            try:
                import claude_narrator
                if claude_narrator.has_usable_key():
                    narration = await claude_narrator.narrate_smart_charge(plan)
            except Exception as e:
                log.debug("evaluate_now narration failed: %s", e)
    return {"plan": plan.to_dict(), "narration": narration or None}


@app.get("/api/devices/capacity")
def api_devices_capacity():
    """List every recorded device with its current capacity (default vs
    user override). Used by the Device tab to render the capacity editor."""
    out = []
    for d in state.energy.list_devices():
        if _is_home_device(d["device_sn"]):
            out.append({"device_sn": d["device_sn"], "name": d.get("name"), "model_code": None,
                        "default_capacity_wh": None, "capacity_wh_override": None,
                        "auto_capacity_wh": _total_capacity_wh(d["device_sn"]),
                        "pack_count": len(state.battery_packs_by_sn.get(d["device_sn"], [])),
                        "effective_capacity_wh": _total_capacity_wh(d["device_sn"]),
                        "read_only": True, "api_family": "home"})
            continue
        default_wh = forecaster.battery_capacity_wh(d.get("model_code"))
        override = d.get("capacity_wh_override")
        # Auto-derived from this device's own pack cache.
        sn = d["device_sn"]
        pack_count = len(state.battery_packs_by_sn.get(sn, []))
        auto_wh: int | None = None
        if pack_count:
            pack_wh = forecaster.expansion_pack_capacity_wh(d.get("model_code"))
            auto_wh = default_wh + pack_count * pack_wh
        effective = override or auto_wh or default_wh
        out.append({
            "device_sn": sn,
            "name": d.get("name"),
            "model_code": d.get("model_code"),
            "default_capacity_wh": default_wh,
            "capacity_wh_override": override,
            "auto_capacity_wh": auto_wh,
            "pack_count": pack_count,
            "effective_capacity_wh": effective,
        })
    return {"devices": out}


@app.post("/api/devices/capacity")
async def api_devices_capacity_set(req: Request):
    """Set or clear the manual total-capacity override for a device. Pass
    `capacity_wh: null` (or omit) to clear; the forecast then falls back
    to the model-default capacity."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    device_sn = (body or {}).get("device_sn")
    if not device_sn:
        raise HTTPException(status_code=400, detail="device_sn required")
    _require_portable_device(device_sn)
    raw = (body or {}).get("capacity_wh")
    capacity_wh = None if raw in (None, "", 0) else raw
    if not state.energy.set_capacity_override(device_sn, capacity_wh):
        raise HTTPException(status_code=400, detail="capacity_wh out of range (500..200000) or device unknown")
    return {"ok": True, "device_sn": device_sn,
            "capacity_wh_override": state.energy.get_capacity_override(device_sn)}


@app.get("/api/debug/cloud_probe")
async def api_debug_cloud_probe():
    """Speculative probe of multiple cloud API endpoints to find data we
    don't currently parse — per-battery state, expansion-pack metadata,
    etc. Returns raw responses; the user can scan for useful keys."""
    rpc = getattr(state.client, "_rpc", None)
    if rpc is None:
        return {"error": "bridge not available", "results": {}}
    try:
        result = await rpc("cloud_probe")
    except Exception as e:
        return {"error": str(e), "results": {}}
    return result


@app.get("/api/debug/raw_props")
async def api_debug_raw_props(device_sn: str | None = None):
    """Diagnostic dump of the raw cloud properties dict for a device.
    Used to identify property keys we don't currently parse — extension-
    battery state, per-PV-port solar, etc. Goes through the bridge RPC."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"error": "no device", "props": {}}
    rpc = getattr(state.client, "_rpc", None)
    if rpc is None:
        return {"error": "bridge not available", "props": {}}
    try:
        result = await rpc("get_raw_props", device_sn=device_sn)
    except Exception as e:
        return {"error": str(e), "props": {}}
    return {"device_sn": device_sn, "props": (result or {}).get("props", {})}


@app.get("/api/devices/battery_packs")
async def api_devices_battery_packs(device_sn: str | None = None,
                                    fresh: bool = False):
    """Per-expansion-battery state. Defaults to the poll-loop cache (refreshed
    every BATTERY_PACK_REFRESH_S). Pass fresh=true to force a live RPC fetch
    — useful for a manual refresh button in the UI."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    active_sn = state.device.device_sn if state.device else None
    cached_packs = state.battery_packs_by_sn.get(device_sn or "", [])
    last_ts = state.last_packs_ts_by_sn.get(device_sn or "", 0.0)
    diag = {
        "active_sn": active_sn,
        "device_sn": device_sn,
        "cached_count": len(cached_packs),
        "last_packs_ts": last_ts,
        "backend": state.backend,
    }
    if not device_sn:
        return {"error": "no device", "packs": [], "_diag": diag}
    # Only return live main_soc_pct for the *active* device — that's the
    # one whose battery_percent is in state.last_status.
    main_pct = (state.last_status or {}).get("battery_percent") if device_sn == active_sn else None
    cached = not fresh and device_sn in state.battery_packs_by_sn
    meta = _pack_metadata(device_sn, time.time())
    if fresh or not cached or meta["stale"]:
        if getattr(state.client, "_rpc", None) is None:
            return {"error": "bridge not available (backend=" + state.backend + ")",
                    "packs": cached_packs, **meta, "_diag": diag}
        await _refresh_packs_for(device_sn, time.time(), force_refresh=fresh)
        meta = _pack_metadata(device_sn, time.time())
    packs = state.battery_packs_by_sn.get(device_sn, [])
    return {"device_sn": device_sn,
            "packs": packs,
            "main_soc_pct": main_pct,
            **meta,
            "cached": cached,
            "no_packs": not packs,
            "_diag": diag}


@app.get("/api/location")
async def api_location_get():
    """Return the stored device location, if any.

    Lazily backfills the human-readable `label` on records that were
    saved via geolocation or raw coords (where the user never typed a
    city name). One reverse-geocode call per location update — the
    label gets persisted, so subsequent GETs return immediately."""
    loc = device_location.get()
    if not loc:
        return {"latitude": None, "longitude": None}
    if not loc.get("label") and loc.get("latitude") is not None:
        try:
            label = await weather_client.reverse_geocode(
                loc["latitude"], loc["longitude"],
            )
            if label and device_location.set_label(label):
                loc["label"] = label
        except Exception as e:
            log.debug("location label backfill failed: %s", e)
    return loc


@app.get("/api/location/geocode")
async def api_location_geocode(q: str = "", count: int = 5):
    """Free-text city/place lookup for the manual-location override UI.
    Proxies Open-Meteo's free geocoding API (no key required) so the
    browser doesn't have to know the upstream URL or hold a CORS
    relationship with it.

    Returns {results: [{name, admin1, country, latitude, longitude,
    timezone}, ...]}. Empty list on miss or transient network failure
    — callers should treat "no results" as a search miss, not a hard
    error.
    """
    return await weather_client.geocode(q, count=count)


@app.post("/api/location")
async def api_location_set(req: Request):
    """Persist the device's latitude + longitude. Called by the browser
       after the user grants the geolocation prompt on the Forecast tab."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    record = device_location.set(
        body.get("latitude"),
        body.get("longitude"),
        label=body.get("label"),
    )
    if record is None:
        raise HTTPException(status_code=400,
                            detail="latitude/longitude out of range")
    # Bust the weather cache so the next forecast pulls for the new coords.
    weather_client.clear_cache()
    state.dashboard_cache.clear()
    state.today_dashboard_cache.clear()
    return record


@app.get("/api/auth/status")
async def api_auth_status():
    """Tell the UI whether the bridge has cloud credentials, and the cloud state.
       This drives the login screen."""
    auth = getattr(state.client, "auth_status", None)
    if not auth:
        # backends like 'mock' or 'native' don't talk to a bridge
        return {
            "has_credentials": True,        # not applicable -> don't show login
            "cloud_state": "n/a",
            "backend": state.backend,
        }
    try:
        info = await auth()
    except Exception as e:
        # bridge unreachable -> show login as a safe default? No — surface error,
        # let UI keep retrying. Return has_credentials=true so we don't trap user
        # behind a login modal during a transient bridge outage.
        return {
            "has_credentials": True,
            "cloud_state": "bridge-unreachable",
            "error": str(e),
            "backend": state.backend,
        }
    info["backend"] = state.backend
    return info


@app.post("/api/auth/credentials")
async def api_set_credentials(body: dict):
    """Validate + persist Jackery cloud credentials. Bridge writes them to keychain
       and restarts the cloud poller."""
    email = (body or {}).get("email", "").strip()
    password = (body or {}).get("password", "")
    region = ((body or {}).get("region") or "US").strip().upper() or "US"
    api_family = ((body or {}).get("api_family") or "portable").strip().lower()
    if api_family not in {"portable", "home"}:
        raise HTTPException(400, "api_family must be portable or home")
    if api_family == "home" and region != "EU":
        raise HTTPException(400, "Jackery Home currently supports the EU region only")
    if not email or not password:
        raise HTTPException(400, "email and password are required")
    setter = getattr(state.client, "set_credentials", None)
    if not setter:
        raise HTTPException(501, "This backend does not support setting credentials")
    try:
        result = await setter(email, password, region, api_family=api_family) if api_family == "home" else await setter(email, password, region)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    state.device = None
    state.last_status = None
    state.account_generation += 1
    state.dashboard_cache.clear()
    state.today_dashboard_cache.clear()
    state.last_cloud_meta = {"api_family": api_family, "read_only": api_family == "home"}
    state.reset_live_history()
    # Kick a fresh connect so connection state updates fast
    asyncio.create_task(connect_device())
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/auth/forget")
async def api_clear_credentials():
    """Wipe stored Jackery cloud credentials. Bridge stops the cloud poller and
       returns to needs-credentials state. UI will show the sign-in screen again."""
    clearer = getattr(state.client, "clear_credentials", None)
    if not clearer:
        raise HTTPException(501, "This backend does not support clearing credentials")
    try:
        result = await clearer()
    except DeviceClientError as e:
        # most common: env vars are pinning the creds
        raise HTTPException(400, str(e)) from e
    # Clear cached telemetry so the UI immediately reflects logged-out state
    state.device = None
    state.last_status = None
    state.account_generation += 1
    state.dashboard_cache.clear()
    state.today_dashboard_cache.clear()
    state.last_cloud_meta = None
    state.reset_live_history()
    state.last_update_ts = None
    await broadcast_status("status")
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.get("/api/automation/rules")
def api_automation_list():
    return {"rules": state.automation.list_rules()}


@app.post("/api/automation/rules")
def api_automation_upsert(body: dict):
    try:
        rule = state.automation.upsert(body or {})
    except AutomationError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "rule": rule}


@app.delete("/api/automation/rules/{rule_id}")
def api_automation_delete(rule_id: str):
    deleted = state.automation.delete(rule_id)
    return {"ok": True, "deleted": deleted}


@app.get("/api/automation/rules/{rule_id}/history")
def api_automation_rule_history(rule_id: str, days: int = 30):
    """Persistent firing log for one rule over the last N days, plus
    paired ON/OFF intervals for the rule's target Kasa plug.

    Returns:
      - `firings`: every successful edge-triggered fire, newest first.
      - `intervals`: ON-time intervals built by walking ALL firings on
        the same kasa_host (so an ON from rule-X paired with an OFF
        from rule-Y still counts as one interval — what the user
        actually experienced on the plug).
      - `total_on_seconds`: sum of interval durations in the window.
    """
    days = max(1, min(int(days), 365))
    firings = state.energy.list_automation_firings(
        rule_id=rule_id, days=days, limit=2000,
    )
    # Find the rule's current Kasa host so we can pair intervals across
    # complementary rules. If the rule has been deleted, fall back to
    # the host recorded on the most recent firing.
    rule = next((r for r in state.automation.list_rules()
                 if r.get("id") == rule_id), None)
    kasa_host = (rule or {}).get("kasa_host")
    if not kasa_host and firings:
        kasa_host = firings[0]["kasa_host"]
    intervals = (state.energy.automation_on_intervals(kasa_host, days=days)
                 if kasa_host else [])
    total_on = sum(i["duration_s"] for i in intervals)
    return {
        "rule_id": rule_id,
        "rule_exists": rule is not None,
        "kasa_host": kasa_host,
        "days": days,
        "firings": firings,
        "intervals": intervals,
        "total_on_seconds": total_on,
    }


@app.get("/api/kasa/credentials")
def api_kasa_creds_status():
    """Tell the UI whether Kasa cloud credentials are saved (without
       returning the password). Used to decide whether to show the
       "credentials needed" banner on newer-device test failures."""
    creds = kasa_creds.load()
    return {
        "has_credentials": creds is not None,
        "email": creds.get("email") if creds else None,
    }


@app.post("/api/kasa/credentials")
def api_kasa_creds_save(body: dict):
    """Persist Kasa cloud-account email + password (encrypted at rest).
       Required for newer Kasa SMART devices (KP125M, EP25, KP405, etc.)."""
    email = ((body or {}).get("email") or "").strip()
    password = ((body or {}).get("password") or "")
    if not email or not password:
        raise HTTPException(400, "email and password are required")
    if not kasa_creds.save(email, password):
        raise HTTPException(500, "failed to save credentials")
    return {"ok": True, "email": email}


@app.delete("/api/kasa/credentials")
def api_kasa_creds_clear():
    kasa_creds.clear()
    return {"ok": True}


@app.get("/api/anthropic/key")
def api_anthropic_key_status():
    """Tell the UI whether an Anthropic API key is saved (without
    returning the key itself). Drives the Settings page status badge
    and gates the smart-charge `claude_enabled` toggle."""
    import anthropic_creds as ac
    return {
        "has_key": ac.has_key() or bool(os.environ.get("ANTHROPIC_API_KEY")),
        "source": "env" if (not ac.has_key() and os.environ.get("ANTHROPIC_API_KEY"))
                  else ("saved" if ac.has_key() else None),
    }


@app.post("/api/anthropic/key")
async def api_anthropic_key_save(body: dict):
    """Validate the candidate key by making a 1-token API call, then
    persist it. We refuse to save a key that doesn't actually work —
    user-side guarantee that flipping `claude_enabled` will produce
    narration instead of silent empty strings."""
    import anthropic_creds as ac
    import claude_narrator
    api_key = ((body or {}).get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(400, "api_key required")
    ok, msg = await claude_narrator.validate_key(api_key)
    if not ok:
        raise HTTPException(400, f"key validation failed: {msg}")
    if not ac.save(api_key):
        raise HTTPException(500, "failed to save key")
    return {"ok": True}


@app.delete("/api/anthropic/key")
def api_anthropic_key_clear():
    """Forget the saved key. The env-var fallback (if set) keeps working."""
    import anthropic_creds as ac
    ac.clear()
    return {"ok": True}


# Cache TTL for Anthropic's /v1/models response — held on AppState
# (state.anthropic_models_cache). Anthropic's API is cheap, but we
# don't want to hammer it on every Settings tab open + we need a
# graceful fallback when the API key is missing or the network is down.
ANTHROPIC_MODELS_CACHE_TTL_S = 5 * 60

# Static fallback list — what the UI offers when no key is configured
# or the live fetch fails. Order = recommended first. IDs match the
# aliases users typically see in Anthropic's docs.
ANTHROPIC_MODELS_FALLBACK: list[dict[str, str]] = [
    {"id": "claude-opus-4-7", "display_name": "Claude Opus 4.7"},
    {"id": "claude-sonnet-4-7", "display_name": "Claude Sonnet 4.7"},
    {"id": "claude-haiku-4-5", "display_name": "Claude Haiku 4.5"},
]

# Substring patterns for model IDs that support the 1M-context beta.
# Applied case-insensitively. Override via env var when Anthropic
# extends 1M to a new family — no code change needed.
#   JACKERY_1M_MODEL_PATTERNS="opus,sonnet"  → flags both families
# As of this writing, only the Opus 4.x line ships with 1M support.
ANTHROPIC_1M_PATTERNS: tuple[str, ...] = tuple(
    p.strip().lower()
    for p in os.environ.get("JACKERY_1M_MODEL_PATTERNS", "opus").split(",")
    if p.strip()
)


def _model_supports_1m(model_id: str) -> bool:
    """Heuristic: does this model id match any configured 1M-capable
    pattern? Used by the UI to decide whether to synthesize a "(1M
    context)" entry alongside the bare model entry in the dropdown."""
    if not model_id:
        return False
    needle = model_id.lower()
    return any(p in needle for p in ANTHROPIC_1M_PATTERNS)


def _annotate_models(models: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Tag each model with `supports_1m` so the UI can decide which
    ones to synthesize a `(1M context)` dropdown variant for. Pure;
    just adds a flag, doesn't filter."""
    return [
        {**m, "supports_1m": _model_supports_1m(m.get("id", ""))}
        for m in models
    ]


@app.get("/api/anthropic/models")
async def api_anthropic_models(refresh: bool = False):
    """Return the list of Claude models the user can pick from, each
    annotated with `supports_1m` (matched against
    JACKERY_1M_MODEL_PATTERNS, default `opus`).

    When an Anthropic API key is configured, fetches the live list
    from the Anthropic API (cached 5 min). When no key is configured
    or the fetch fails, falls back to a static list of well-known
    aliases. Always succeeds — the UI dropdown will always have
    options to render.

    `refresh=true` busts the cache."""
    import anthropic_creds as ac
    now = time.time()
    if not refresh and (now - state.anthropic_models_cache["ts"]) < ANTHROPIC_MODELS_CACHE_TTL_S:
        cached = state.anthropic_models_cache["models"]
        if cached:
            return {"models": _annotate_models(cached), "source": "cache"}

    api_key = ac.load() or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_no_key"}

    try:
        from anthropic import AsyncAnthropic
    except ImportError:
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_no_sdk"}

    try:
        client = AsyncAnthropic(api_key=api_key)
        # SDK exposes models.list() but the page is small enough that
        # one call is fine.
        page = await client.models.list(limit=50)
        models = [
            {"id": m.id, "display_name": getattr(m, "display_name", m.id)}
            for m in (page.data or [])
        ]
    except Exception as e:
        log.info("anthropic models list failed (%s); using fallback", e)
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_fetch_failed",
                "error": str(e)[:200]}

    if not models:
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_empty"}
    state.anthropic_models_cache["ts"] = now
    state.anthropic_models_cache["models"] = models
    return {"models": _annotate_models(models), "source": "live"}


@app.get("/api/anthropic/prefs")
def api_anthropic_prefs_get():
    """Current model preference per role (advisor, narrator). Defaults
    fill in missing keys so the UI always renders something."""
    import anthropic_prefs
    return anthropic_prefs.get_all()


@app.post("/api/anthropic/prefs")
async def api_anthropic_prefs_save(body: dict):
    """Persist any subset of the user's preferences. Missing keys
    leave the existing preference untouched.

    Accepted fields:
      - advisor_model:           Claude model id for the advisor role
      - advisor_1m_context:      bool — send context-1m beta header
      - advisor_thinking_effort: "low" | "medium" | "high"
      - narrator_model:          Claude model id for the narrator role

    Returns the resulting full snapshot so the UI can re-render."""
    import anthropic_prefs
    body = body or {}
    advisor_model = body.get("advisor_model")
    narrator_model = body.get("narrator_model")
    raw_1m = body.get("advisor_1m_context")
    advisor_1m = bool(raw_1m) if raw_1m is not None else None
    advisor_effort = body.get("advisor_thinking_effort")
    provider = body.get("provider")
    openai_advisor_model = body.get("openai_advisor_model")
    openai_narrator_model = body.get("openai_narrator_model")
    openai_advisor_effort = body.get("openai_advisor_effort")
    if all(v is None for v in (advisor_model, narrator_model, advisor_1m,
                               advisor_effort, provider, openai_advisor_model,
                               openai_narrator_model, openai_advisor_effort)):
        raise HTTPException(400, "at least one preference field required")
    return anthropic_prefs.set_models(
        provider=provider,
        advisor_model=advisor_model,
        advisor_1m_context=advisor_1m,
        advisor_thinking_effort=advisor_effort,
        narrator_model=narrator_model,
        openai_advisor_model=openai_advisor_model,
        openai_narrator_model=openai_narrator_model,
        openai_advisor_effort=openai_advisor_effort,
    )


# ---------------------------------------------------------------------------
# OpenAI provider — key management, model list, and the AI-provider selector.
# Mirrors the /api/anthropic/* endpoints so the Settings UI is symmetric.
# ---------------------------------------------------------------------------
OPENAI_MODELS_CACHE_TTL_S = 5 * 60

# Static fallback offered when no key is configured or the live fetch
# fails. Order = recommended first. o-series = reasoning (advisor);
# gpt-4o-mini = cheap/fast (narrator).
OPENAI_MODELS_FALLBACK: list[dict[str, str]] = [
    {"id": "o4-mini", "display_name": "o4-mini (reasoning)"},
    {"id": "o3", "display_name": "o3 (reasoning)"},
    {"id": "gpt-4.1", "display_name": "GPT-4.1"},
    {"id": "gpt-4o", "display_name": "GPT-4o"},
    {"id": "gpt-4o-mini", "display_name": "GPT-4o mini"},
]


@app.get("/api/openai/key")
def api_openai_key_status():
    """Whether an OpenAI API key is saved (without returning it)."""
    import openai_creds as oc
    return {
        "has_key": oc.has_key() or bool(os.environ.get("OPENAI_API_KEY")),
        "source": "env" if (not oc.has_key() and os.environ.get("OPENAI_API_KEY"))
                  else ("saved" if oc.has_key() else None),
    }


@app.post("/api/openai/key")
async def api_openai_key_save(body: dict):
    """Validate the candidate OpenAI key with a 1-token call, then persist."""
    import claude_narrator
    import openai_creds as oc
    api_key = ((body or {}).get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(400, "api_key required")
    ok, msg = await claude_narrator.validate_key(api_key, provider="openai")
    if not ok:
        raise HTTPException(400, f"key validation failed: {msg}")
    if not oc.save(api_key):
        raise HTTPException(500, "failed to save key")
    return {"ok": True}


@app.delete("/api/openai/key")
def api_openai_key_clear():
    """Forget the saved OpenAI key. The env-var fallback (if set) stays."""
    import openai_creds as oc
    oc.clear()
    return {"ok": True}


@app.get("/api/openai/models")
async def api_openai_models(refresh: bool = False):
    """List OpenAI chat models the user can pick from. Live list (cached
    5 min) when a key is configured; static fallback otherwise. Always
    succeeds so the dropdown always renders."""
    import openai_creds as oc
    now = time.time()
    if not refresh and (now - state.openai_models_cache["ts"]) < OPENAI_MODELS_CACHE_TTL_S:
        cached = state.openai_models_cache["models"]
        if cached:
            return {"models": cached, "source": "cache"}
    api_key = oc.load() or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return {"models": OPENAI_MODELS_FALLBACK, "source": "fallback_no_key"}
    try:
        from openai import AsyncOpenAI
    except ImportError:
        return {"models": OPENAI_MODELS_FALLBACK, "source": "fallback_no_sdk"}
    try:
        client = AsyncOpenAI(api_key=api_key)
        page = await client.models.list()
        # Only chat-capable families are useful here; filter to gpt-*/o*.
        models = [
            {"id": m.id, "display_name": m.id}
            for m in (page.data or [])
            if m.id.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-"))
        ]
        models.sort(key=lambda m: m["id"])
    except Exception as e:
        log.info("openai models list failed (%s); using fallback", e)
        return {"models": OPENAI_MODELS_FALLBACK,
                "source": "fallback_fetch_failed", "error": str(e)[:200]}
    if not models:
        return {"models": OPENAI_MODELS_FALLBACK, "source": "fallback_empty"}
    state.openai_models_cache["ts"] = now
    state.openai_models_cache["models"] = models
    return {"models": models, "source": "live"}


@app.get("/api/ai/provider")
def api_ai_provider_get():
    """Active AI provider + per-provider key status, for the Settings UI."""
    import anthropic_creds as ac
    import anthropic_prefs
    import openai_creds as oc
    return {
        "provider": anthropic_prefs.get_provider(),
        "anthropic_has_key": ac.has_key() or bool(os.environ.get("ANTHROPIC_API_KEY")),
        "openai_has_key": oc.has_key() or bool(os.environ.get("OPENAI_API_KEY")),
    }


@app.post("/api/ai/provider")
def api_ai_provider_set(body: dict):
    """Switch the active AI provider ('anthropic' | 'openai')."""
    import anthropic_prefs
    provider = ((body or {}).get("provider") or "").strip().lower()
    if provider not in anthropic_prefs.VALID_PROVIDERS:
        raise HTTPException(400, f"provider must be one of {anthropic_prefs.VALID_PROVIDERS}")
    anthropic_prefs.set_models(provider=provider)
    return {"provider": anthropic_prefs.get_provider()}


@app.get("/api/kasa/devices")
async def api_kasa_devices():
    """Discover Kasa devices on the LAN. May return [] if Docker bridge
       networking blocks UDP broadcasts — caller should still allow manual
       IP entry as a fallback."""
    try:
        return {"devices": await kasa_client.discover()}
    except kasa_client.KasaError as e:
        raise HTTPException(500, str(e)) from e


@app.post("/api/kasa/test")
async def api_kasa_test(body: dict):
    """Toggle a specific Kasa device by IP — used on the rule-editor "Test"
       button so the user can confirm the IP works before saving the rule."""
    host = (body or {}).get("host")
    on = bool((body or {}).get("on"))
    if not host:
        raise HTTPException(400, "host required")
    try:
        result = await kasa_client.set_state(str(host), on)
    except kasa_client.KasaError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, **result}


@app.get("/api/kasa/status")
async def api_kasa_status(host: str):
    """Read the current on/off state of a single Kasa device."""
    try:
        return {"ok": True, **(await kasa_client.status(host))}
    except kasa_client.KasaError as e:
        raise HTTPException(400, str(e)) from e


# ---- saved Kasa device registry (separate from rules) ----
def _enrich_kasa_for_ui(d: dict) -> dict:
    """Surface the registry's cached probe state on the wire shape the
    UI expects: `online`/`is_on`/`error`/`status` derived from the
    last reconciler outcome."""
    return {
        **d,
        "is_on": d.get("last_known_is_on"),
        "online": state.kasa.is_online(d),
        "status": state.kasa.status_of(d),
        "error": d.get("last_error"),
        "last_seen_ts": d.get("last_seen_ts"),
    }


@app.get("/api/kasa/saved")
async def api_kasa_saved_list(refresh: bool = False,
                              jackery_sn: str | None = None):
    """Return saved Kasa devices. If `jackery_sn` is provided, restrict
    to plugs assigned to that Jackery (or unassigned legacy entries).

    By default returns CACHED probe state from the kasa_reconciler_loop
    background task (every ~5 min, exponential backoff per device on
    failure). If `refresh=true`, force an immediate parallel probe and
    update the cache — useful for the user's "I just plugged it back
    in, refresh now" path. Both routes update the persisted
    consecutive_failures counter."""
    devices = state.kasa.list_devices(jackery_device_sn=jackery_sn)
    if not refresh or not devices:
        return {"devices": [_enrich_kasa_for_ui(d) for d in devices]}

    async def _probe(d):
        try:
            info = await kasa_client.status(d["host"])
            await _kasa_update_probe_and_notify(
                d["host"], success=True,
                is_on=info.get("is_on"),
                model=info.get("model"),
                alias=info.get("alias"),
            )
        except Exception as e:
            await _kasa_update_probe_and_notify(
                d["host"], success=False, error=str(e),
            )
        return _enrich_kasa_for_ui(state.kasa.get(d["host"]) or d)

    enriched = await asyncio.gather(*[_probe(d) for d in devices])
    return {"devices": list(enriched)}


@app.get("/api/kasa/health")
def api_kasa_health():
    """Lightweight summary the dashboard polls to decide whether to
    show the Automation tab dot. No probing — reads cached state."""
    return {
        "offline_count": state.kasa.offline_count(),
        "device_count": len(state.kasa.list_devices()),
    }


@app.post("/api/kasa/saved")
async def api_kasa_saved_upsert(body: dict):
    """Add or update a saved Kasa device. Probes the device first so the
    saved record always has accurate model/alias and `last_tested`
    reflects a real successful contact. Pass `jackery_device_sn` to
    assign the plug to a specific Jackery (smart-charge / per-device
    rule pickers filter by this); empty string explicitly unassigns;
    omitting the field leaves the existing assignment alone."""
    host = ((body or {}).get("host") or "").strip()
    requested_alias = ((body or {}).get("alias") or "").strip()
    if not host:
        raise HTTPException(400, "host required")
    try:
        info = await kasa_client.status(host)
    except kasa_client.KasaError as e:
        raise HTTPException(400, str(e)) from e
    # Distinguish "not provided" (None) from "explicit unassign" ("").
    j_sn = body.get("jackery_device_sn", None) if isinstance(body, dict) else None
    saved = state.kasa.upsert(
        host=host,
        alias=requested_alias or info.get("alias") or "",
        model=info.get("model"),
        type_=info.get("type"),
        mark_tested=True,
        jackery_device_sn=j_sn,
    )
    return {"ok": True, "device": {**saved, "is_on": info.get("is_on")}}


@app.delete("/api/kasa/saved/{host:path}")
async def api_kasa_saved_delete(host: str):
    """Delete a saved device. Doesn't touch any rule that references it —
       those rules will start failing on next evaluation, visible in Logs."""
    deleted = state.kasa.delete(host)
    in_use = [r for r in state.automation.list_rules() if r.get("kasa_host") == host]
    return {"ok": True, "deleted": deleted,
            "rules_referencing": [r["id"] for r in in_use]}


@app.get("/api/events")
async def api_events(limit: int = 100, since: float = 0.0):
    """Return the bridge's recent event log (auth, poll, mqtt, session, etc.)
       for the dashboard's Logs tab. `since` is unix-seconds; older events
       are filtered out so the UI can do incremental polling cheaply."""
    fetcher = getattr(state.client, "get_events", None)
    if not fetcher:
        # Mock backend has no event log — return empty so the tab still loads.
        return {"events": []}
    try:
        events = await fetcher(limit=limit, since=since)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    return {"events": events}


@app.get("/api/settings")
def api_settings_get():
    """Return the schema (label/hint/min/max/value for each setting) so the
       UI can render the form without hardcoding it."""
    return {"settings": user_settings.schema()}


@app.post("/api/settings")
def api_settings_post(body: dict):
    """Persist setting overrides to /data/settings.json. Out-of-range values
       are clamped to the schema bounds. Changes take effect on next poll
       cycle of the server / bridge — no restart needed."""
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    new_values = user_settings.update(body)
    return {"ok": True, "settings": new_values}


@app.post("/api/set_output")
async def api_set_output(body: dict):
    """Toggle one of the device's outputs (AC/DC/USB/Car) via the cloud MQTT
       channel. Body: {port: 'ac'|'dc'|'usb'|'car', on: bool,
                       device_sn: optional}.

    `device_sn` lets the per-browser view route the toggle to the device
    the user is actually looking at — without it, the bridge sends the
    command to whatever device it happens to be polling, which silently
    targets the wrong Jackery for any browser whose view doesn't match
    the bridge-active device. Defaults to the bridge-active SN when
    omitted (back-compat for older clients)."""
    port = (body or {}).get("port")
    on = bool((body or {}).get("on"))
    device_sn = (body or {}).get("device_sn") or None
    if port not in ("ac", "dc", "usb", "car"):
        raise HTTPException(400, "port must be one of: ac, dc, usb, car")
    _require_portable_device(device_sn)
    setter = getattr(state.client, "set_output", None)
    if not setter:
        raise HTTPException(501, "Backend does not support output toggles")
    off_state = None
    off_token = None
    target_sn = None
    if port == "ac" and not on:
        target_sn = device_sn or (state.device.device_sn if state.device else None)
        if target_sn:
            off_state = inverter_watchdog.get_state(target_sn)
            off_token = object()
            off_state.pending_user_off_intents.add(off_token)
            _cancel_watchdog_cycles(target_sn)
    try:
        await setter(port, on, device_sn=device_sn)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    else:
        if target_sn:
            # Start the usual grace after acknowledgement, even when the
            # command was queued for more than a minute. Pending intent
            # tokens protect the interval before acknowledgement.
            current = inverter_watchdog.get_state(target_sn)
            inverter_watchdog.record_user_off(
                current, now_ts=max(time.time(), current.last_user_off_ts))
    finally:
        if off_state is not None:
            off_state.pending_user_off_intents.discard(off_token)
    return {"ok": True, "port": port, "on": on, "device_sn": device_sn}


@app.get("/api/inverter_watchdog/config")
def api_inverter_watchdog_config(device_sn: str | None = None):
    """Return this device's persisted AC recovery preference and default."""
    device_sn, model_code = _inverter_watchdog_device_context(device_sn)
    override = state.energy.get_device_param(
        device_sn, _INVERTER_WATCHDOG_ENABLED_KEY)
    return {
        "device_sn": device_sn,
        "model_code": model_code,
        "enabled": _inverter_watchdog_enabled(device_sn, model_code),
        "source": "user" if override and override.get("value") is not None
                  else "default",
    }


@app.put("/api/inverter_watchdog/config")
def api_set_inverter_watchdog_config(body: dict):
    """Change AC auto-recovery for one device; takes effect on the next poll."""
    device_sn, model_code = _inverter_watchdog_device_context(
        body.get("device_sn"))
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(400, "enabled must be true or false")
    if enabled:
        _require_portable_device(device_sn)
    state.energy.set_device_param(
        device_sn, _INVERTER_WATCHDOG_ENABLED_KEY,
        int(enabled), source="user")
    if not enabled:
        _cancel_watchdog_cycles(device_sn)
        inverter_watchdog.reset_state(device_sn)
    log.info("inverter_watchdog: %s for %s (model_code=%s)",
             "enabled" if enabled else "disabled", device_sn, model_code)
    return api_inverter_watchdog_config(device_sn)


@app.get("/api/inverter_watchdog/status")
def api_inverter_watchdog_status(device_sn: str | None = None):
    """Per-device watchdog snapshot for the UI. Returns attempts so far
    (0 = idle), error_message (set after max retries exhausted), and
    timestamps. UI uses error_message to decorate the AC button."""
    device_sn, model_code = _inverter_watchdog_device_context(device_sn)
    if not _inverter_watchdog_enabled(device_sn, model_code):
        return {"device_sn": device_sn, "state": None}
    rs = inverter_watchdog.get_state(device_sn)
    return {"device_sn": device_sn,
            "state": inverter_watchdog.state_to_dict(rs)}


@app.post("/api/inverter_watchdog/dismiss")
def api_inverter_watchdog_dismiss(device_sn: str | None = None):
    """Reset the watchdog error. The next AC=OFF observation will start
    a fresh retry sequence. Called from the UI's dismiss click on the
    AC button's error badge."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device — pass device_sn explicitly")
    _cancel_watchdog_cycles(device_sn)
    inverter_watchdog.dismiss_error(inverter_watchdog.get_state(device_sn))
    return {"ok": True, "device_sn": device_sn}


@app.post("/api/pause_polling")
async def api_pause_polling(body: dict | None = None):
    """Pause the cloud poller so the user can use the phone app without the
       bridge stealing the session back. Body: {seconds: int} (default 600)."""
    seconds = int((body or {}).get("seconds") or 600)
    pauser = getattr(state.client, "pause_polling", None)
    if not pauser:
        raise HTTPException(501, "Backend does not support pause_polling")
    try:
        result = await pauser(seconds)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    await broadcast_status("status")
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/resume_polling")
async def api_resume_polling():
    """Cancel any active pause / contested cooldown and reclaim the cloud session."""
    resumer = getattr(state.client, "resume_polling", None)
    if not resumer:
        raise HTTPException(501, "Backend does not support resume_polling")
    try:
        result = await resumer()
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    await broadcast_status("status")
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/select_device")
async def api_select_device(body: dict):
    device_id = (body or {}).get("device_id")
    if not device_id:
        raise HTTPException(400, "device_id required")
    select = getattr(state.client, "select_device", None)
    if not select:
        raise HTTPException(501, "Backend does not support device switching")
    try:
        result = await select(str(device_id))
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    # Clear cached device + telemetry IMMEDIATELY so the UI stops showing the
    # old device while the next poll is in flight. The Device tab will go to
    # "—" for ~1-2s, then refill with the new device's name/SN.
    state.device = None
    state.last_status = None
    state.last_update_ts = None
    state.reset_live_history()
    await broadcast_status("status")

    asyncio.create_task(force_poll())
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/view/select_device")
async def api_view_select_device(body: dict, request: Request, response: Response):
    """Per-browser device-view picker. Sets a `view_device_id` cookie so
    this browser's UI renders that Jackery's data, without changing what
    the bridge polls (every device is polled on every tick) or which
    device the automation worker manages. Two browsers can therefore
    look at different Jackerys at the same time without stomping each
    other.

    Validates against the current account's known devices so a typo
    can't poison the cookie. Also bumps the connected WS (if any) so
    the same browser's open WebSocket switches view immediately
    instead of waiting until reconnect."""
    device_id = (body or {}).get("device_id")
    if not device_id:
        raise HTTPException(400, "device_id required")
    cloud = state.last_cloud_meta or {}
    devs = cloud.get("devices") or []
    if not any(str(d.get("device_id")) == str(device_id) for d in devs):
        raise HTTPException(404, "device not found in current account")
    api_auth.set_app_cookie(response, VIEW_DEVICE_COOKIE, str(device_id),
                            VIEW_DEVICE_COOKIE_TTL_S)
    # Update only THIS browser's open WS connections so the next
    # broadcast switches view without waiting for a reconnect. We
    # identify "this browser" by the auth session cookie — uniquely
    # per-login — instead of by prior view_device_id, which would
    # incorrectly bump another browser that happened to share the same
    # prior selection (e.g. both still on the bridge-active default).
    # That earlier prior-view match caused a 2s "jump back and forth"
    # on the other screen: the WS pushed the wrong-bumped view while
    # the safety-net /api/status poll continued to read its actual
    # cookie and snapped back.
    request_auth = request.cookies.get(auth.COOKIE_NAME)
    new_id = str(device_id)
    for _ws, info in state.ws_clients.items():
        # Only bump the requester's own session. If auth isn't enabled
        # (no users yet), request_auth is None — fall back to the old
        # prior-view match because there's no per-browser identifier.
        if request_auth is not None:
            if info.get("auth_token") == request_auth:
                info["view_id"] = new_id
        else:
            if info.get("view_id") == request.cookies.get(VIEW_DEVICE_COOKIE):
                info["view_id"] = new_id
    # Push an immediate refresh so the UI doesn't wait for the next
    # poll tick to repaint.
    await broadcast_status("status")
    return {"ok": True, "device_id": new_id}


async def force_poll():
    # Give the bridge a moment to swap its active device + clear stale telemetry
    await asyncio.sleep(0.5)
    try:
        status_dict = await state.client.poll()
    except Exception:
        return

    # Refresh the cached DeviceInfo regardless of whether telemetry came back —
    # the bridge clears its cloud_telemetry on device-switch, so the very next
    # poll often returns telemetry=None but DOES return the new device dict.
    new_dev = getattr(state.client, "device_info", None)
    if new_dev is not None:
        state.device = new_dev

    if status_dict:
        state.last_source = status_dict.pop("_source", state.last_source)
        state.last_cloud_meta = status_dict.pop("_cloud", state.last_cloud_meta)
        state.last_status = status_dict
        state.last_update_ts = time.time()

    await broadcast_status("telemetry")


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # Mirror the HTTP-side auth gate. WS doesn't go through the FastAPI
    # http middleware, so we have to check the same session cookie here.
    auth_token: str | None = None
    if auth.has_user():
        auth_token = ws.cookies.get(auth.COOKIE_NAME)
        if not auth.verify_session(auth_token):
            await ws.close(code=1008)  # policy violation
            return
    # Stash both the per-browser view selection AND the auth session
    # token from the cookie. The auth token uniquely identifies a
    # browser session — used by /api/view/select_device to bump only
    # this browser's WSes when the cookie changes, instead of
    # spuriously dragging other browsers along.
    view_id = ws.cookies.get(VIEW_DEVICE_COOKIE) or None
    await ws.accept()
    state.ws_clients[ws] = {"view_id": view_id, "auth_token": auth_token}
    try:
        await ws.send_text(json.dumps({
            "type": "snapshot",
            "data": await asyncio.to_thread(serialize_status, view_device_id=view_id),
        }))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        state.ws_clients.pop(ws, None)


# ==========================================================================
# Backup & Restore
# ==========================================================================
# Daily snapshot of /data to a remote SMB/CIFS share. Configured + monitored
# from the Settings page. The actual work lives in backup.py — this section
# is a thin REST veneer.
#
# Two auth tiers:
#   - Normal endpoints: require an authenticated session (covered by the
#     global /api/* middleware).
#   - "setup_restore_*" endpoints: usable BEFORE first-run setup, so a
#     user installing on a new NAS can pull their data back from backup
#     without first creating a fresh admin account on top of an empty DB.
#     They self-disable as soon as auth.has_user() becomes True.

@app.get("/api/backup/credentials")
def api_backup_creds_status():
    """Return the saved SMB credentials with the password redacted.
    Drives the "configured / not configured" UI state in the Settings
    page."""
    return {
        "has_credentials": backup_creds.has_credentials(),
        "remote": backup_creds.public_view(),
    }


# Required fields per transport. Kept here (rather than imported from
# backup_creds) so the API can return a clean 400 with a "missing fields"
# message before we even try to save / test. backup_creds.save() also
# validates, but this layer gives nicer error feedback for the UI.
_BACKUP_REQUIRED_PER_TRANSPORT: dict[str, tuple[str, ...]] = {
    "smb": ("host", "share", "username", "password"),
    "rsync_ssh": ("host", "ssh_user", "ssh_key", "target_dir"),
    "rsyncd": ("host", "rsync_module", "rsyncd_user", "rsyncd_password"),
    "rsyncd_ssh": ("host", "ssh_user", "ssh_password", "rsync_module"),
}


def _build_backup_creds_from_body(body: dict) -> dict:
    """Normalise an incoming /api/backup/* body into a creds dict.
    Defaults `transport` to "smb" so callers (login.html's setup
    restore wizard, the legacy SMB UI before transport-aware JS lands)
    that don't pass it keep working unchanged.

    Raises HTTPException(400) on unknown transport or missing fields.
    """
    transport = (body.get("transport") or "smb").strip() or "smb"
    if transport not in _BACKUP_REQUIRED_PER_TRANSPORT:
        raise HTTPException(400, f"unknown transport: {transport!r}")
    required = _BACKUP_REQUIRED_PER_TRANSPORT[transport]
    missing = [k for k in required if not body.get(k)]
    if missing:
        raise HTTPException(
            400,
            f"required fields missing for {transport}: {', '.join(missing)}",
        )
    return {**body, "transport": transport}


@app.post("/api/backup/credentials")
def api_backup_creds_save(body: dict):
    """Persist remote-backup credentials. Body shape varies by transport:

      smb:       {transport:"smb",       host, share, subdir?, username,
                  password, domain?}
      rsync_ssh: {transport:"rsync_ssh", host, ssh_user, ssh_key,
                  target_dir}
      rsyncd:    {transport:"rsyncd",    host, rsync_module,
                  target_subpath?, rsyncd_user, rsyncd_password}

    `transport` defaults to "smb" if omitted. Saving overwrites any
    prior config. The save itself doesn't validate connectivity — the
    UI is expected to call /api/backup/test immediately after to
    surface errors before the user leaves the form."""
    creds = _build_backup_creds_from_body(body or {})
    if not backup_creds.save(**creds):
        raise HTTPException(500, "failed to save backup credentials")
    return {"ok": True}


@app.delete("/api/backup/credentials")
def api_backup_creds_clear():
    backup_creds.clear()
    return {"ok": True}


@app.post("/api/backup/test")
async def api_backup_test(body: dict | None = None):
    """Connectivity test: write a probe file, read it back, delete it.
    Doesn't run a real backup. Returns {ok, latency_ms} on success or
    {ok: False, error: ...} on failure. Runs in a thread since the
    underlying smbclient/rsync calls block.

    If `body` includes a `host` field, the supplied creds are tested
    instead of the saved ones — lets the UI validate before persisting.
    Otherwise the saved creds are loaded and tested.
    """
    creds = None
    if body and body.get("host"):
        creds = _build_backup_creds_from_body(body)
    return await asyncio.to_thread(backup.test_connectivity, creds)


@app.get("/api/backup/discover")
async def api_backup_discover():
    """Sweep the container's local subnet for SMB hosts (port 445).
    Drives the auto-discovery hint on the Settings → Backup card when
    no credentials are saved yet. Returns:
        {"hosts": [{"ip":..., "name":..., "port":445}, ...]}
    Latency is bounded (~5s worst case on a /24). Best-effort: returns
    an empty list rather than erroring if the subnet can't be inferred.
    """
    hosts = await asyncio.to_thread(backup_discover.discover_smb_hosts)
    return {"hosts": hosts}


@app.post("/api/backup/list-shares")
async def api_backup_list_shares(body: dict):
    """Enumerate share names on a host using supplied creds. The UI uses
    this to populate the share dropdown after the user has typed host +
    username + password. Returns {ok, shares} or {ok: False, error}.

    We deliberately don't fall back to saved creds here — discovery is
    only useful while the user is actively configuring a NEW destination.
    """
    body = body or {}
    host = (body.get("host") or "").strip()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    domain = (body.get("domain") or "WORKGROUP").strip()
    if not host or not username or not password:
        raise HTTPException(400, "host, username, password are required")
    return await asyncio.to_thread(
        backup_discover.list_shares,
        host, username, password, domain=domain,
    )


@app.post("/api/backup/list-rsync-modules")
async def api_backup_list_rsync_modules(body: dict):
    """Enumerate rsyncd modules on a server. Used by the UI to populate
    the module dropdown after the user has filled in host + creds for
    the rsyncd or rsyncd_ssh transports — same UX as Synology Hyper
    Backup's "Backup module" auto-fill. Returns {ok, modules} or
    {ok: False, error}.

    For rsyncd_ssh: needs host + ssh_port + ssh_user + ssh_password.
    For rsyncd:     needs host + rsyncd_user + rsyncd_password.
    """
    body = body or {}
    transport = (body.get("transport") or "").strip()
    if transport not in ("rsyncd", "rsyncd_ssh"):
        raise HTTPException(400, "transport must be 'rsyncd' or 'rsyncd_ssh'")
    host = (body.get("host") or "").strip()
    if not host:
        raise HTTPException(400, "host is required")
    if transport == "rsyncd_ssh":
        creds = {
            "transport": "rsyncd_ssh",
            "host": host,
            "ssh_port": int(body.get("ssh_port") or 22),
            "ssh_user": (body.get("ssh_user") or "").strip(),
            "ssh_password": body.get("ssh_password") or "",
        }
        if not creds["ssh_user"] or not creds["ssh_password"]:
            raise HTTPException(400, "ssh_user and ssh_password are required")
    else:
        creds = {
            "transport": "rsyncd",
            "host": host,
            "rsyncd_user": (body.get("rsyncd_user") or "").strip(),
            "rsyncd_password": body.get("rsyncd_password") or "",
        }
        if not creds["rsyncd_user"] or not creds["rsyncd_password"]:
            raise HTTPException(400, "rsyncd_user and rsyncd_password are required")
    return await asyncio.to_thread(backup.list_rsync_modules, creds)


@app.get("/api/backup/status")
def api_backup_status():
    """Top-level UI status: whether backups are configured, when the last
    successful run was, and the last 20 run results (success+failure).
    Cheap — reads /data/backup-status.json."""
    return backup.get_status()


@app.post("/api/backup/run")
async def api_backup_run_now():
    """Trigger a one-shot backup right now. Same code path as the
    scheduled run, including post-upload retention pruning. Returns
    the BackupResult so the UI can show inline success/failure
    without waiting for the next status poll."""
    keep = user_settings.get("backup_keep_count")
    result = await asyncio.to_thread(backup.run_backup, keep_count=keep)
    return result.as_dict()


@app.get("/api/backup/snapshots")
async def api_backup_list_snapshots():
    """List every snapshot directory on the remote share. Used by the
    Restore picker."""
    snaps = await asyncio.to_thread(backup.list_remote_snapshots)
    return {"snapshots": snaps}


@app.post("/api/backup/restore")
async def api_backup_restore(body: dict):
    """Restore a named snapshot into /data.

    Body:
      {
        "snapshot": "2026-05-02_030000",
        "scope":    {"full": true}        // OR
                    {"files": ["energy.db", "settings.json"]}
      }

    The encryption key is restored only if scope.include_key is true
    AND the manifest contains it.
    """
    body = body or {}
    snapshot = (body.get("snapshot") or "").strip()
    if not snapshot:
        raise HTTPException(400, "snapshot is required")
    scope = body.get("scope") or {"full": True}
    return await asyncio.to_thread(
        backup.run_restore,
        snapshot_dir_name=snapshot, scope=scope,
    )


# ---- fresh-install restore ----------------------------------------------
# These three endpoints are exempt from the auth middleware (see
# _AUTH_PUBLIC_PREFIXES below). They self-disable once the admin user is
# created. The UX flow on a new NAS install:
#   1. User hits the dashboard, gets redirected to /setup.
#   2. /setup page offers "Restore from backup" alongside "Create account".
#   3. If they pick restore: enter SMB creds -> test -> list snapshots ->
#      pick one -> restore -> redirect to /setup so they can sign in (the
#      restored auth.json contains their old credentials, so login works).
#
# Why a separate endpoint set instead of just exempting the main ones:
# we don't want pre-auth callers poking at /api/backup/run (which writes
# fresh data on a remote) or modifying credentials in a way that
# affects an already-set-up app.

def _require_no_user():
    if auth.has_user():
        raise HTTPException(403, "already_set_up")


@app.post("/api/backup/setup_restore/test")
async def api_backup_setup_restore_test(body: dict):
    """Pre-auth connectivity test. Same logic as /api/backup/test but
    only works on a fresh install. Accepts the same per-transport body
    shape as /api/backup/credentials."""
    _require_no_user()
    creds = _build_backup_creds_from_body(body or {})
    return await asyncio.to_thread(backup.test_connectivity, creds)


@app.post("/api/backup/setup_restore/snapshots")
async def api_backup_setup_restore_snapshots(body: dict):
    """Pre-auth snapshot listing."""
    _require_no_user()
    creds = _build_backup_creds_from_body(body or {})
    snaps = await asyncio.to_thread(backup.list_remote_snapshots, creds)
    return {"snapshots": snaps}


@app.post("/api/backup/setup_restore/restore")
async def api_backup_setup_restore_run(body: dict):
    """Pre-auth restore. Drops the snapshot into /data and persists the
    creds for the daily backup loop. After this returns ok=True the
    UI redirects to /login (the restored auth.json has the old user)."""
    _require_no_user()
    body = body or {}
    snapshot = (body.get("snapshot") or "").strip()
    if not snapshot:
        raise HTTPException(400, "snapshot is required")
    creds = _build_backup_creds_from_body(body)
    scope = body.get("scope") or {"full": True}
    result = await asyncio.to_thread(
        backup.run_restore,
        snapshot_dir_name=snapshot, scope=scope, creds=creds,
    )
    if result.get("ok"):
        # Persist the same creds so the daily loop can keep
        # backing up to the same destination after the user signs in.
        backup_creds.save(**creds)
    return result


# Static UI. Two dashboards ship side by side: "/" opens whichever one the
# `default_ui_version` setting names; /v2 and /classic always open theirs.
_SHELL_CACHE: dict[str, tuple[float, bytes, str]] = {}


def ui_build() -> str:
    """Short id that changes whenever any file under web/ changes. Stamped
    into asset URLs and the V2 shell, so a page left open (or a cache in
    front of us) can never pair a new shell with old scripts."""
    stamp = max(p.stat().st_mtime for p in WEB_DIR.iterdir() if p.is_file())
    cached = _SHELL_CACHE.get("__build__")
    if cached and cached[0] == stamp:
        return cached[2]
    digest = hashlib.sha256()
    for path in sorted(WEB_DIR.iterdir()):
        if path.is_file():
            digest.update(path.name.encode() + b"\0" + path.read_bytes())
    build = digest.hexdigest()[:12]
    _SHELL_CACHE.clear()
    _SHELL_CACHE["__build__"] = (stamp, b"", build)
    return build


def _shell(name: str) -> Response:
    build = ui_build()
    cached = _SHELL_CACHE.get(name)
    if not cached:
        html = (WEB_DIR / name).read_text(encoding="utf-8")
        html = re.sub(r'(/static/[\w.-]+\.(?:js|css))"', rf'\1?v={build}"', html)
        cached = (0.0, html.replace("__UI_BUILD__", build).encode("utf-8"), build)
        _SHELL_CACHE[name] = cached
    # Revalidate on every load; the ETag still allows a cheap 304.
    return Response(cached[1], media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-cache", "ETag": f'"{name}-{build}"'})


@app.get("/")
def index(ui: str | None = None):
    # "?ui=v1" is the link the first V2 release used for the classic tabs;
    # pages still open from that release keep working.
    classic = ui == "v1" or user_settings.get("default_ui_version") != 2
    return _shell("index.html" if classic else "v2.html")


@app.get("/v2")
def index_v2():
    return _shell("v2.html")


@app.get("/classic")
def index_classic():
    return _shell("index.html")


# PWA manifest + service worker MUST live at the site root for the browser
# to honor them as PWA assets — `/static/sw.js` would have a scope limited
# to `/static/`, breaking the install + offline-shell flow.
@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(WEB_DIR / "manifest.webmanifest",
                        media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return FileResponse(WEB_DIR / "sw.js",
                        media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


# Wrap StaticFiles to send `Cache-Control: no-cache` so caching CDNs (e.g.
# Cloudflare in front of a Tunnel) revalidate every request instead of
# happily serving 14-hour-old CSS after a deploy. ETag handling already
# makes revalidation cheap — `no-cache` doesn't mean "don't store", just
# "always check with origin first".
class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):  # type: ignore[override]
        resp = await super().get_response(path, scope)
        if "cache-control" not in {k.lower() for k in resp.headers.keys()}:
            resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _NoCacheStaticFiles(directory=WEB_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    # No log setup of uvicorn's own: its lines go through safe_log like all others.
    uvicorn.run(app, host=host, port=port, log_level="info", log_config=None)
