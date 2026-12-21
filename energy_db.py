"""
Energy aggregator: integrates instantaneous input/output power readings into
energy (Wh) per device, persists them in SQLite, and serves time-bucketed
history + lifetime totals.

Design:
  - Each call to record(device_sn, ts, input_w, output_w) computes Wh accrued
    since the previous reading for that device (trapezoidal integration), and
    UPSERTs into a per-minute bucket. Idle/restart gaps > 10 minutes are
    treated as zero-power gaps so they don't inflate totals.
  - `samples` table: one row per (device_sn, bucket_minute) with summed Wh in/out
    and last seen instantaneous values. Compact and cheap to query.
  - `devices` table: friendly metadata for the UI.
  - All queries are read-only & wrapped in short transactions; safe to call
    concurrently with the aggregator.

Storage path is configurable via JACKERY_DB env var.
"""
from __future__ import annotations

import bisect
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypedDict

from automation_tables import AutomationTablesMixin
from forecast_guard import PlanningEvidence
from forecast_tables import ForecastTablesMixin
from measurement_quality import SCHEMA as QUALITY_SCHEMA
from measurement_quality import MeasurementQualityMixin, overlaps


class EnergyWindow(TypedDict):
    """Energy totals over a single window. `since` is the unix timestamp
    the window starts at (omitted on lifetime since lifetime has no
    start)."""
    input_wh: float
    output_wh: float
    solar_wh: float


class EnergyWindowSince(EnergyWindow):
    since: int


class DeviceTotals(TypedDict):
    """Shape returned by EnergyDB.totals(device_sn). Lifetime + three
    rolling windows. The server may decorate this with `today_savings`,
    `lifetime_savings`, and `cost_plan` before sending it to the UI —
    those are added in server._decorate_totals_with_savings."""
    device_sn: str
    lifetime: EnergyWindow
    today: EnergyWindowSince
    last_7d: EnergyWindowSince
    last_30d: EnergyWindowSince

log = logging.getLogger("energy_db")

# Default DB location: env > Docker /data > workspace
DEFAULT_DB = (
    os.environ.get("JACKERY_DB")
    or ("/data/energy.db" if Path("/data").is_dir() else None)
    or str(Path(__file__).parent / "energy.db")
)

# If two readings are >10 min apart, assume the device was off in between
# (don't extrapolate; just record the new sample as a fresh starting point).
MAX_GAP_S = 600

# Aggregation bucket size in seconds (60 = per-minute)
BUCKET_S = 60
SUNSET_FORECAST_CAPTURE_WINDOW_S = 15 * 60


SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_sn   TEXT PRIMARY KEY,
    name        TEXT,
    model_code  INTEGER,
    model_name  TEXT,
    first_seen  INTEGER,
    last_seen   INTEGER,
    capacity_wh_override INTEGER  -- user-set total capacity (e.g. with extension batteries); NULL = use model default
);

CREATE TABLE IF NOT EXISTS samples (
    device_sn   TEXT NOT NULL,
    bucket      INTEGER NOT NULL,    -- unix epoch (seconds), floored to BUCKET_S
    input_wh    REAL NOT NULL DEFAULT 0,
    output_wh   REAL NOT NULL DEFAULT 0,
    solar_wh    REAL NOT NULL DEFAULT 0,
    ac_input_wh REAL NOT NULL DEFAULT 0,
    last_input_w   INTEGER,
    last_output_w  INTEGER,
    last_solar_w   INTEGER,
    last_ac_input_w INTEGER,
    last_battery_pct INTEGER,
    last_source_ts REAL,           -- bridge receipt time, not monitor poll time
    last_soc_source_ts REAL,       -- receipt time of the rb field specifically
    last_soc_source TEXT,          -- http | mqtt; NULL for legacy/unknown
    sample_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (device_sn, bucket)
);

CREATE INDEX IF NOT EXISTS idx_samples_bucket ON samples(bucket);
CREATE INDEX IF NOT EXISTS idx_samples_dev_bucket ON samples(device_sn, bucket);

CREATE TABLE IF NOT EXISTS forecast_predictions (
    device_sn     TEXT NOT NULL,
    made_at       INTEGER NOT NULL,   -- hour-aligned unix epoch (when made)
    target        INTEGER NOT NULL,   -- hour-aligned unix epoch (when about)
    predicted_soc REAL NOT NULL,
    PRIMARY KEY (device_sn, made_at, target)
);
CREATE INDEX IF NOT EXISTS idx_pred_target ON forecast_predictions(device_sn, target);

-- Smart-charge controller decision log. Every periodic tick (5 min) writes
-- one row capturing what the controller decided AND why. Used to audit
-- behavior over time and to compute predicted-vs-actual analytics (cf.
-- forecast_predictions joined to samples).
CREATE TABLE IF NOT EXISTS smart_charge_decisions (
    decided_at    INTEGER NOT NULL,
    device_sn     TEXT NOT NULL,
    mode          TEXT NOT NULL,       -- off | test | active
    action        TEXT NOT NULL,       -- on | off | skip
    executed      INTEGER NOT NULL DEFAULT 0,  -- 0 = test/skipped, 1 = Kasa actually toggled
    reason        TEXT,
    current_soc_pct           REAL,
    predicted_sunrise_soc_pct REAL,
    target_sunrise_soc_pct    REAL,
    deficit_kwh               REAL,
    window_start              INTEGER,
    window_end                INTEGER,
    sunrise_ts                INTEGER,
    cheapest_rate             REAL,
    narration                 TEXT,
    baseline_predicted_sunrise_soc_pct REAL,
    input_snapshot_json TEXT,         -- exact tick inputs, retained for 30 days
    PRIMARY KEY (decided_at, device_sn)
);
CREATE INDEX IF NOT EXISTS idx_sc_decided ON smart_charge_decisions(decided_at);
CREATE INDEX IF NOT EXISTS idx_sc_sunrise ON smart_charge_decisions(sunrise_ts);

-- Mirror of smart_charge_decisions for the *solar* charge controller, which
-- toggles a separate Kasa plug to divert surplus solar to an EV/heater/etc.
-- Decision direction is inverted: smart_charge brings grid power IN to the
-- Jackery during cheap TOU windows; solar_charge sends Jackery power OUT to
-- a downstream load when solar is producing more than home demand and the
-- overnight reserve is safe. Schema is intentionally similar so the
-- dashboard analytics can reuse the same query patterns.
CREATE TABLE IF NOT EXISTS solar_charge_decisions (
    decided_at    INTEGER NOT NULL,
    device_sn     TEXT NOT NULL,
    mode          TEXT NOT NULL,       -- off | test | active
    action        TEXT NOT NULL,       -- on | off | skip
    executed      INTEGER NOT NULL DEFAULT 0,
    reason        TEXT,
    current_soc_pct                       REAL,
    -- Predicted sunrise SOC assuming the controller keeps making the same
    -- ON/OFF decisions going forward (the "with diversion" projection).
    predicted_sunrise_soc_pct             REAL,
    -- Counterfactual: predicted sunrise SOC if we leave the plug OFF for
    -- the rest of the day. Used by compute_plan to decide whether
    -- diverting is safe (must satisfy baseline >= target + safety margin).
    baseline_predicted_sunrise_soc_pct    REAL,
    target_sunrise_soc_pct                REAL,
    -- Instantaneous values that drove THIS decision (snapshotted for audit
    -- so a "why did it turn off at 3:47pm" review needs no time-machine).
    solar_w                               REAL,
    load_w                                REAL,
    surplus_w                             REAL,  -- solar_w - load_w
    car_load_w                            REAL,  -- configured assumption
    plug_state_before                     TEXT,  -- "on" | "off"
    PRIMARY KEY (decided_at, device_sn)
);
CREATE INDEX IF NOT EXISTS idx_solar_sc_decided ON solar_charge_decisions(decided_at);

-- Daily denormalized summary: one row per (local-date, device) with the
-- noteworthy moments labelled — sunset SOC + sunrise SOC, predicted vs
-- actual. Filled progressively by the smart-charge tick: predicted values
-- written when the moment is in the future; actual values written once
-- it's in the past and a sample exists. Cheap to query for daily checks
-- and ML-style tuning over time.
-- Hourly weather observations (GHI + cloud cover) from Open-Meteo's
-- past_days response. Persisted so a future offline learning job can
-- correlate weather with our actual solar production WITHOUT re-fetching
-- (Open-Meteo deletes their archive after a while; once we've seen a
-- value we keep it).
CREATE TABLE IF NOT EXISTS weather_observations (
    ts              INTEGER NOT NULL,    -- hour-aligned unix epoch
    ghi_w_m2        REAL NOT NULL,
    cloud_cover_pct REAL,
    direct_w_m2     REAL,                -- direct part of ghi (horizontal)
    diffuse_w_m2    REAL,                -- diffuse part of ghi
    model           TEXT,                -- source, e.g. ecmwf_ifs025+ncep_nbm_conus; NULL before 2026-12
    PRIMARY KEY (ts)
);

-- Latest full weather forecast (future hours), persisted so the app can
-- serve a real last-good 5-day forecast when the Open-Meteo API is
-- unreachable, and survive restarts (the in-memory cache does not).
-- Replaced wholesale on each successful fetch; refreshed from Open-Meteo
-- whenever it is available.
CREATE TABLE IF NOT EXISTS weather_forecast (
    ts              INTEGER NOT NULL,    -- hour-aligned unix epoch (future)
    ghi_w_m2        REAL NOT NULL,
    cloud_cover_pct REAL,
    direct_w_m2     REAL,
    diffuse_w_m2    REAL,
    fetched_at      INTEGER NOT NULL,    -- when this forecast was pulled
    model           TEXT,                -- source of the hour (see weather_observations)
    PRIMARY KEY (ts)
);

CREATE TABLE IF NOT EXISTS daily_solar_summary (
    date           TEXT NOT NULL,         -- YYYY-MM-DD in user's local TZ
    device_sn      TEXT NOT NULL,
    sunset_ts      INTEGER,
    sunrise_ts     INTEGER,                -- the NEXT sunrise (tomorrow's)
    predicted_sunset_soc_pct  REAL,
    actual_sunset_soc_pct     REAL,
    predicted_sunrise_soc_pct REAL,
    actual_sunrise_soc_pct    REAL,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (date, device_sn)
);

CREATE TABLE IF NOT EXISTS battery_packs (
    ts              INTEGER NOT NULL,     -- unix epoch when sampled
    parent_sn       TEXT NOT NULL,        -- main device SN
    pack_sn         TEXT NOT NULL,        -- expansion battery SN
    device_order    INTEGER,              -- position in iOS app (0..N)
    soc_pct         REAL,                 -- rb
    input_w         REAL,                 -- ip
    output_w        REAL,                 -- op
    internal_temp_c REAL,                 -- it
    error_code      INTEGER,              -- ec
    source_ts       REAL,                 -- bridge receipt time; NULL for legacy
    source          TEXT,                 -- http | mqtt
    PRIMARY KEY (ts, parent_sn, pack_sn)
);

CREATE INDEX IF NOT EXISTS idx_battery_packs_parent_ts
    ON battery_packs(parent_sn, ts);

CREATE TABLE IF NOT EXISTS algorithm_suggestions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      INTEGER NOT NULL,
    device_sn       TEXT,                  -- NULL = global (forecaster const)
    kind            TEXT NOT NULL,         -- 'config' | 'anomaly'
    target          TEXT,                  -- e.g. 'smart_charge.max_charge_w'
    current_value   TEXT,                  -- JSON-encoded
    proposed_value  TEXT,                  -- JSON-encoded
    reasoning       TEXT,
    confidence      TEXT,                  -- 'high' | 'medium' | 'low'
    severity        TEXT,                  -- 'info' | 'warn' (anomalies only)
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending|applied|dismissed
    decided_at      INTEGER,
    decided_by      TEXT                   -- 'user' | 'auto-expired'
);

CREATE INDEX IF NOT EXISTS idx_alg_sugg_device_status
    ON algorithm_suggestions(device_sn, status, created_at);

CREATE TABLE IF NOT EXISTS algorithm_changes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    suggestion_id   INTEGER REFERENCES algorithm_suggestions(id),
    applied_at      INTEGER NOT NULL,
    device_sn       TEXT,
    target          TEXT NOT NULL,
    old_value       TEXT,
    new_value       TEXT,
    reasoning       TEXT
);

CREATE INDEX IF NOT EXISTS idx_alg_changes_device_ts
    ON algorithm_changes(device_sn, applied_at);

-- Automation rule firing history. Append-only — one row per successful
-- edge-trigger firing. Replaces the in-memory `last_fired` overwrite
-- with a real audit log: which rule fired, when, what action, what
-- the SOC was, and which Kasa plug it acted on. Used by the Automation
-- tab's "View history" view + by duration calculations that pair
-- consecutive ON/OFF firings on the same plug.
CREATE TABLE IF NOT EXISTS automation_firings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fired_at        INTEGER NOT NULL,        -- unix epoch
    rule_id         TEXT NOT NULL,
    rule_name       TEXT,                    -- snapshot at fire time so renames don't blank history
    action          TEXT NOT NULL,           -- 'on' | 'off'
    kasa_host       TEXT NOT NULL,           -- target plug (used for duration pairing)
    jackery_sn      TEXT,                    -- which device's SOC drove the firing
    soc_at_fire     REAL,                    -- battery_pct at the moment we fired
    trigger         TEXT,                    -- 'soc' | future expansion
    operator        TEXT,                    -- '<' | '<=' | '=' | '>=' | '>'
    threshold       REAL                     -- the rule's value field
);

CREATE INDEX IF NOT EXISTS idx_automation_firings_rule_ts
    ON automation_firings(rule_id, fired_at);
CREATE INDEX IF NOT EXISTS idx_automation_firings_host_ts
    ON automation_firings(kasa_host, fired_at);

-- Generic per-device parameter store. Keyed by (device_sn, key) with
-- exactly one row per param; the resolution ladder (user override >
-- fitted value > catalog/probe > default) collapses into a single
-- write that records the source. UI / forecaster reads via
-- resolve_device_param(...) so all per-device parameters share the
-- same resolution policy: DB → live fit → catalog/probe → default →
-- ask user. See DEVICE_PARAM_KEYS below for the canonical list.
CREATE TABLE IF NOT EXISTS device_params (
    device_sn   TEXT NOT NULL,
    key         TEXT NOT NULL,
    value       REAL,
    source      TEXT NOT NULL,    -- 'user' | 'fit' | 'probe' | 'catalog' | 'default'
    n_samples   INTEGER,          -- fit-source: how many windows; null otherwise
    confidence  TEXT,             -- 'low' | 'medium' | 'high' | NULL
    note        TEXT,             -- optional free-text (e.g. cloud probe key path)
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (device_sn, key)
);
"""

# Canonical list of per-device parameter keys the resolver knows about.
# Adding a new key here gets it into the Device-tab "Learned parameters"
# panel + the AI advisor's per-device context automatically.
DEVICE_PARAM_KEYS: dict[str, dict[str, Any]] = {
    "battery_capacity_wh": {
        "label": "Battery capacity",
        "unit": "Wh",
        "description": "Total system capacity used by the SOC simulator.",
    },
    "max_charge_w": {
        "label": "Learned AC charge rate",
        "unit": "W",
        "description": "Automatically learned sustained AC input. Uses 1,000 W until enough reliable minute readings exist; not a device power command.",
    },
    "inverter_overhead_pct": {
        "label": "Inverter overhead",
        "unit": "ratio",
        "description": "Fraction of throughput lost as heat in DC→AC conversion. 0.10 (10%) is typical for modern LiFePO4 inverters.",
    },
    "parasitic_w": {
        "label": "Parasitic baseline",
        "unit": "W",
        "description": "Constant draw that doesn't scale with AC throughput — BMS, idle inverter, pack-balancing, DC-bus losses. 50W is typical for single-unit setups; multi-pack rigs commonly fit 200-500W.",
    },
    "charge_efficiency": {
        "label": "Charge efficiency",
        "unit": "ratio",
        "description": "Stored Wh per input Wh. 0.85-0.95 is typical.",
    },
    "solar_coefficient": {
        "label": "Solar coefficient",
        "unit": "W per W/m²",
        "description": "Effective panel array size — fitted from observed solar vs sunlight (direct and diffuse separately once there is enough history).",
    },
}


def _opt_float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _weather_row(r: tuple, model: str | None = None) -> dict:
    """(ts, ghi, cloud, direct, diffuse, ...) → the dict the forecaster
    reads. The split is left out for hours stored without it, the source
    model for hours stored without one."""
    row = {"ts": r[0], "ghi_w_m2": r[1], "cloud_cover_pct": r[2]}
    if r[3] is not None and r[4] is not None:
        row.update(direct_w_m2=r[3], diffuse_w_m2=r[4])
    if model is not None:
        row["model"] = model
    return row


# AC input above this means the unit is on the grid (same floor the history
# query uses to count AC minutes).
GRID_ON_W = 50


class EnergyDB(MeasurementQualityMixin, ForecastTablesMixin, AutomationTablesMixin):
    """Top-level energy DB.

    The bulk of read/write methods are direct members below
    (samples + devices + history + battery_packs + suggestions).
    Two narrowly-scoped table groups are pulled out into mixins to keep
    this file navigable:
      - forecast_tables.ForecastTablesMixin: forecast_predictions table
      - automation_tables.AutomationTablesMixin: smart_charge_decisions
        + automation_firings tables
    Mixin methods are first-class on EnergyDB instances — no caller
    changes when methods move between this class and a mixin."""

    # Whether a device's home loads run straight from the grid while it
    # charges (its AC input reading is then the battery's share only). The
    # server points this at the charging settings; a class attribute so
    # read-only readers share it.
    grid_carries_home = staticmethod(lambda device_sn: False)

    def _grid_sql(self, device_sn: str, suffix: str = "wh") -> str:
        """SQL for one minute's energy (or power) bought from the grid.

        `ac_input_*` stays the battery-side reading that the forecaster's
        fits rely on. On a bypass device the grid also carries the home for
        every minute the unit is taking AC, so what was bought is both."""
        ac, out = (("ac_input_wh", "output_wh") if suffix == "wh"
                   else ("last_ac_input_w", "last_output_w"))
        if not self.grid_carries_home(device_sn):
            return ac
        return f"({ac} + CASE WHEN last_ac_input_w > {GRID_ON_W} THEN {out} ELSE 0 END)"

    def __init__(self, path: str = DEFAULT_DB) -> None:
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # per-device last-reading state for trapezoidal integration
        self._last: dict[str, tuple[float, ...]] = {}
        # ^ device_sn -> (ts, input_w, output_w, solar_w, ac_input_w)
        self._init()
        log.info("Energy DB at %s", path)

    @contextmanager
    def _conn(self):
        with self._lock:
            readonly = getattr(self, "_read_only", False)
            db_path = Path(self.path).resolve().as_uri() + "?mode=ro" if readonly else self.path
            con = sqlite3.connect(db_path, timeout=5.0, uri=readonly)
            # sqlite3.Row supports BOTH index access (r[0]) and dict-style
            # access (r["device_sn"]), so flipping this on is backwards-
            # compatible with all existing index-based callers and lets
            # new code write `dict(r)` to materialize a row in one step.
            con.row_factory = sqlite3.Row
            try:
                if not readonly:
                    con.execute("PRAGMA journal_mode=WAL")
                    con.execute("PRAGMA synchronous=NORMAL")
                yield con
                con.commit()
            finally:
                con.close()

    def readonly_reader(self) -> EnergyDB:
        """Read existing WAL data without taking the telemetry writer's lock.

        Do not initialize/migrate the schema. SQLite mode=ro also prevents
        accidental writes from this dashboard worker connection.
        """
        reader = object.__new__(type(self))
        reader.path = self.path
        reader._lock = threading.Lock()
        reader._read_only = True
        return reader

    def today_solar_wh(self, device_sn: str) -> float:
        """Today's solar total, without scanning lifetime/rolling totals."""
        with self._conn() as c:
            row = c.execute(
                "SELECT COALESCE(SUM(solar_wh),0) FROM samples "
                "WHERE device_sn = ? AND bucket >= ?",
                (device_sn, _start_of_day(int(time.time()))),
            ).fetchone()
        return float(row[0])

    def _init(self) -> None:
        with self._conn() as c:
            c.executescript(SCHEMA)
            c.executescript(QUALITY_SCHEMA)
            # Backfill columns added after the original schema ship — pre-v0.1.0
            # databases won't have solar_wh / last_solar_w; ALTER TABLE adds them
            # with DEFAULT so existing rows are valid.
            existing = {row[1] for row in c.execute(
                "PRAGMA table_info(samples)").fetchall()}
            if "solar_wh" not in existing:
                c.execute("ALTER TABLE samples ADD COLUMN solar_wh REAL NOT NULL DEFAULT 0")
            if "last_solar_w" not in existing:
                c.execute("ALTER TABLE samples ADD COLUMN last_solar_w INTEGER")
            if "ac_input_wh" not in existing:
                c.execute("ALTER TABLE samples ADD COLUMN ac_input_wh REAL NOT NULL DEFAULT 0")
            if "last_ac_input_w" not in existing:
                c.execute("ALTER TABLE samples ADD COLUMN last_ac_input_w INTEGER")
            # solar_charge_diverted_wh: portion of output_wh in this bucket
            # that was intentionally routed to a downstream load by the
            # solar_charge controller (EV charger, etc.). NOT subtracted
            # from output_wh — output_wh stays raw, this is an annotation.
            # forecaster.fit_load_profile subtracts it before fitting so
            # the learned demand model isn't polluted by intentional
            # diversion. Backfills with 0 on pre-existing buckets, which
            # is correct (no diversion before this feature shipped).
            if "solar_charge_diverted_wh" not in existing:
                c.execute("ALTER TABLE samples ADD COLUMN "
                          "solar_charge_diverted_wh REAL NOT NULL DEFAULT 0")
            # Do not invent receipt timestamps for historical observations.
            for column, sql_type in (("last_source_ts", "REAL"),
                                     ("last_soc_source_ts", "REAL"),
                                     ("last_soc_source", "TEXT")):
                if column not in existing:
                    c.execute(f"ALTER TABLE samples ADD COLUMN {column} {sql_type}")
            existing_packs = {row[1] for row in c.execute(
                "PRAGMA table_info(battery_packs)").fetchall()}
            for column, sql_type in (("source_ts", "REAL"), ("source", "TEXT")):
                if column not in existing_packs:
                    c.execute(f"ALTER TABLE battery_packs ADD COLUMN {column} {sql_type}")
            # devices table: capacity override (added in v0.2.0+ for users with
            # extension batteries stacked on the 5000 Plus / etc.).
            existing_dev = {row[1] for row in c.execute(
                "PRAGMA table_info(devices)").fetchall()}
            if "capacity_wh_override" not in existing_dev:
                c.execute("ALTER TABLE devices ADD COLUMN capacity_wh_override INTEGER")
            # smart_charge_decisions: baseline_predicted_sunrise_soc_pct added
            # so we can distinguish floor-clamp (predicted == target) from
            # structural pessimism (baseline well under target) on historic
            # rows. Pre-existing rows stay NULL — only new ticks fill it.
            existing_sc = {row[1] for row in c.execute(
                "PRAGMA table_info(smart_charge_decisions)").fetchall()}
            if "baseline_predicted_sunrise_soc_pct" not in existing_sc:
                c.execute(
                    "ALTER TABLE smart_charge_decisions "
                    "ADD COLUMN baseline_predicted_sunrise_soc_pct REAL"
                )
            if "input_snapshot_json" not in existing_sc:
                c.execute("ALTER TABLE smart_charge_decisions ADD COLUMN input_snapshot_json TEXT")
            c.execute("CREATE INDEX IF NOT EXISTS idx_sc_input_retention "
                      "ON smart_charge_decisions(decided_at) WHERE input_snapshot_json IS NOT NULL")
            # daily_solar_summary: predictions_made_at tracks when the row's
            # predicted_* values were last written (NOT bumped by backfill of
            # actual_*). Used by the Forecast tab to filter the headline
            # MAE to predictions made by post-cutoff code, so wild errors
            # from older buggy code don't drag the displayed accuracy down.
            # Sunlight split into its direct and diffuse parts, which tilted
            # panels respond to differently, and the weather model(s) an hour
            # came from. NULL on hours stored before.
            for table in ("weather_observations", "weather_forecast"):
                existing_wx = {row[1] for row in c.execute(
                    f"PRAGMA table_info({table})").fetchall()}
                for column, kind in (("direct_w_m2", "REAL"), ("diffuse_w_m2", "REAL"), ("model", "TEXT")):
                    if column not in existing_wx:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            existing_ds = {row[1] for row in c.execute(
                "PRAGMA table_info(daily_solar_summary)").fetchall()}
            if "predictions_made_at" not in existing_ds:
                c.execute(
                    "ALTER TABLE daily_solar_summary "
                    "ADD COLUMN predictions_made_at INTEGER"
                )
                # Backfill existing rows: use sunset_ts as the proxy for
                # when the day's predictions were finalized. By the time
                # sunset arrives, the predicted_sunset_soc_pct has stopped
                # being updated for that day (the next tick targets the
                # next day). Imperfect but better than NULL.
                c.execute(
                    "UPDATE daily_solar_summary "
                    "SET predictions_made_at = COALESCE(sunset_ts, sunrise_ts) "
                    "WHERE predictions_made_at IS NULL"
                )
            for column, sql_type in (
                ("sunset_forecast_soc_pct", "REAL"),
                ("sunset_forecast_made_at", "INTEGER"),
                ("sunset_forecast_sunrise_ts", "INTEGER"),
                ("sunset_forecast_actual_soc_pct", "REAL"),
            ):
                if column not in existing_ds:
                    c.execute(f"ALTER TABLE daily_solar_summary ADD COLUMN {column} {sql_type}")

    # ---------- ingestion ----------
    def upsert_device(self, device_sn: str, name: str | None,
                      model_code: int | None,
                      model_name: str | None) -> None:
        if not device_sn:
            return
        now = int(time.time())
        with self._conn() as c:
            c.execute(
                """INSERT INTO devices (device_sn, name, model_code, model_name,
                                        first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(device_sn) DO UPDATE SET
                     name = COALESCE(excluded.name, devices.name),
                     model_code = COALESCE(excluded.model_code, devices.model_code),
                     model_name = COALESCE(excluded.model_name, devices.model_name),
                     last_seen = excluded.last_seen
                """,
                (device_sn, name, model_code, model_name, now, now),
            )

    def record(self, device_sn: str, ts: float,
               input_w: float, output_w: float,
               battery_pct: int | None = None,
               solar_w: float = 0.0,
               ac_input_w: float = 0.0,
               solar_charge_diverted_w: float = 0.0,
               source_ts: float | None = None,
               soc_source_ts: float | None = None,
               soc_source: str | None = None) -> None:
        """Integrate (input_w, output_w, solar_w, ac_input_w, diverted_w)
        since last reading for this device.

        `ac_input_w` is the AC/grid charging power (the device's `acip`
        field), tracked separately so cost accounting knows what was
        paid-for vs free.

        `solar_charge_diverted_w` is the instantaneous draw of any
        downstream load currently being driven by the solar_charge
        controller (e.g. EV charger). It's a subset of `output_w`:
        output_w already includes it, this argument annotates how much
        of output is intentional diversion. The trapezoidal integration
        gives the right partial-bucket fraction when the plug toggles
        mid-bucket. forecaster.fit_load_profile subtracts the integrated
        column before learning demand so diversion doesn't pollute the
        load model. Pass 0 (default) when the controller is OFF or the
        plug isn't part of the Jackery output chain."""
        if not device_sn:
            return
        if self.measurement_quarantined(device_sn, ts):
            self._last.pop(device_sn, None)
            return
        prev = self._last.get(device_sn)
        self._last[device_sn] = (ts, float(input_w), float(output_w),
                                  float(solar_w), float(ac_input_w),
                                  float(solar_charge_diverted_w))
        if prev is None:
            return  # need two samples to integrate
        # Back-compat: pre-feature ticks stored a 5-tuple. Defensively
        # unpack as 6 with a 0 default.
        if len(prev) == 5:
            prev_ts, prev_in, prev_out, prev_solar, prev_ac = prev
            prev_div = 0.0
        else:
            prev_ts, prev_in, prev_out, prev_solar, prev_ac, prev_div = prev
        dt = ts - prev_ts
        if dt <= 0 or dt > MAX_GAP_S:
            return
        # Trapezoidal: avg power times dt, in seconds
        in_wh = ((prev_in + input_w) / 2.0) * (dt / 3600.0)
        out_wh = ((prev_out + output_w) / 2.0) * (dt / 3600.0)
        solar_wh = ((prev_solar + solar_w) / 2.0) * (dt / 3600.0)
        ac_wh = ((prev_ac + ac_input_w) / 2.0) * (dt / 3600.0)
        div_wh = ((prev_div + solar_charge_diverted_w) / 2.0) * (dt / 3600.0)
        # Physical-reality clamp: diverted energy in this interval CAN'T
        # exceed total output energy. If the Jackery delivered 500W
        # during this dt but the solar_charge controller (which doesn't
        # know whether anything's actually plugged in) was reporting
        # 1300W diverted, the smaller value is the truth: you can't
        # divert more than the inverter actually pushed out. Pre-fix,
        # the controller would happily record full car_load_w while
        # the plug was electrically ON but nothing was drawing —
        # leading to "diverted=21Wh, output=7Wh" buckets that
        # over-counted today's diversion by 5+ kWh in a single
        # overnight session.
        div_wh = min(div_wh, out_wh)
        bucket = int(ts // BUCKET_S) * BUCKET_S

        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if overlaps(c, device_sn, bucket, bucket + BUCKET_S):
                self._last.pop(device_sn, None)
                return
            c.execute(
                """INSERT INTO samples
                       (device_sn, bucket, input_wh, output_wh, solar_wh, ac_input_wh,
                        solar_charge_diverted_wh,
                        last_input_w, last_output_w, last_solar_w, last_ac_input_w,
                        last_battery_pct, last_source_ts, last_soc_source_ts,
                        last_soc_source, sample_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                   ON CONFLICT(device_sn, bucket) DO UPDATE SET
                     input_wh = input_wh + excluded.input_wh,
                     output_wh = output_wh + excluded.output_wh,
                     solar_wh = solar_wh + excluded.solar_wh,
                     ac_input_wh = ac_input_wh + excluded.ac_input_wh,
                     solar_charge_diverted_wh = solar_charge_diverted_wh
                                                + excluded.solar_charge_diverted_wh,
                     last_input_w = excluded.last_input_w,
                     last_output_w = excluded.last_output_w,
                     last_solar_w = excluded.last_solar_w,
                     last_ac_input_w = excluded.last_ac_input_w,
                     last_battery_pct = COALESCE(excluded.last_battery_pct,
                                                 last_battery_pct),
                     last_source_ts = excluded.last_source_ts,
                     last_soc_source_ts = excluded.last_soc_source_ts,
                     last_soc_source = excluded.last_soc_source,
                     sample_count = sample_count + 1
                """,
                (device_sn, bucket, in_wh, out_wh, solar_wh, ac_wh, div_wh,
                 int(input_w), int(output_w), int(solar_w), int(ac_input_w),
                 battery_pct, source_ts, soc_source_ts, soc_source),
            )

    # ---------- queries ----------
    def list_devices(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                """SELECT device_sn, name, model_code, model_name,
                          first_seen, last_seen, capacity_wh_override
                   FROM devices ORDER BY last_seen DESC"""
            ).fetchall()
        return [dict(r) for r in rows]

    def get_capacity_override(self, device_sn: str) -> int | None:
        if not device_sn:
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT capacity_wh_override FROM devices WHERE device_sn = ?",
                (device_sn,),
            ).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def set_capacity_override(self, device_sn: str,
                              capacity_wh: int | None) -> bool:
        """Set or clear the user's manual total-capacity override. Pass None
        to clear (forecast falls back to the model-code default). Sanity
        bounds: 500..200000 Wh — anything outside is rejected."""
        if not device_sn:
            return False
        if capacity_wh is not None:
            try:
                capacity_wh = int(capacity_wh)
            except (TypeError, ValueError):
                return False
            if not 500 <= capacity_wh <= 200_000:
                return False
        with self._conn() as c:
            c.execute(
                "UPDATE devices SET capacity_wh_override = ? WHERE device_sn = ?",
                (capacity_wh, device_sn),
            )
        return True

    def today_totals(self, device_sn: str) -> dict:
        """Indexed current-day read; never scan lifetime or rolling windows."""
        since = _start_of_day(int(time.time()))
        with self._conn() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(input_wh),0), COALESCE(SUM(output_wh),0), "
                "COALESCE(SUM(solar_wh),0), COALESCE(SUM(solar_charge_diverted_wh),0), "
                "COALESCE(SUM(ac_input_wh),0), "
                f"COALESCE(SUM({self._grid_sql(device_sn)}),0) FROM samples "
                "WHERE device_sn=? AND bucket>=?", (device_sn, since),
            ).fetchone()
        return {"device_sn": device_sn, "today": {
            "input_wh": row[0], "output_wh": row[1], "solar_wh": row[2],
            "solar_charge_diverted_wh": row[3], "ac_input_wh": row[4],
            "grid_wh": row[5], "since": since,
        }}

    def totals(self, device_sn: str) -> DeviceTotals:
        """Lifetime + windowed totals for a single device."""
        now = int(time.time())
        windows = {
            "today": _start_of_day(now),
            "last_7d": now - 7 * 86400,
            "last_30d": now - 30 * 86400,
        }
        with self._conn() as c:
            out: dict[str, Any] = {"device_sn": device_sn}
            # Lifetime
            r = c.execute(
                "SELECT COALESCE(SUM(input_wh),0), COALESCE(SUM(output_wh),0), "
                "COALESCE(SUM(solar_wh),0), "
                "COALESCE(SUM(solar_charge_diverted_wh),0), "
                "COALESCE(SUM(ac_input_wh),0), "
                f"COALESCE(SUM({self._grid_sql(device_sn)}),0) "
                "FROM samples WHERE device_sn = ?", (device_sn,)
            ).fetchone()
            out["lifetime"] = {"input_wh": r[0], "output_wh": r[1],
                               "solar_wh": r[2],
                               "solar_charge_diverted_wh": r[3],
                               "ac_input_wh": r[4], "grid_wh": r[5]}
            # Windows
            for label, since in windows.items():
                r = c.execute(
                    "SELECT COALESCE(SUM(input_wh),0), COALESCE(SUM(output_wh),0), "
                    "COALESCE(SUM(solar_wh),0), "
                    "COALESCE(SUM(solar_charge_diverted_wh),0), "
                    "COALESCE(SUM(ac_input_wh),0), "
                    f"COALESCE(SUM({self._grid_sql(device_sn)}),0) "
                    "FROM samples WHERE device_sn = ? AND bucket >= ?",
                    (device_sn, since),
                ).fetchone()
                out[label] = {"input_wh": r[0], "output_wh": r[1],
                              "solar_wh": r[2],
                              "solar_charge_diverted_wh": r[3],
                              "ac_input_wh": r[4], "grid_wh": r[5],
                              "since": since}
        return out  # type: ignore[return-value]

    def all_totals(self) -> list[dict]:
        return [self.totals(d["device_sn"]) | {"name": d["name"]}
                for d in self.list_devices()]

    def daily_rollup(self, device_sn: str, days: int = 90,
                     tz_offset_s: int = 0) -> list[dict]:
        """Per-LOCAL-day energy rollups for the Energy tab's daily view
        (served by /api/energy/daily). One GROUP BY over `samples` keyed
        on date(bucket + tz_offset_s, 'unixepoch') — shifting the epoch
        by the user's UTC offset before taking the date is what makes a
        23:30 local bucket land on the local day instead of the next UTC
        day; without it every evening's solar tail would bleed into
        tomorrow's bar. Records (peak solar day, peak consumption day,
        etc.) are computed CLIENT-side from this payload, so peaks and
        SOC extremes ride along per row — no second query. kWh values
        are rounded to 2dp (the UI shows 2dp anyway; rounding here keeps
        the payload compact over 365 rows). MIN/MAX of last_battery_pct
        ignore NULLs naturally in SQLite; all-NULL days return None."""
        since = int(time.time()) - int(days) * 86400
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT date(bucket + ?, 'unixepoch') AS d,
                          COALESCE(SUM(solar_wh), 0) AS sol_wh,
                          COALESCE(SUM(output_wh), 0) AS out_wh,
                          COALESCE(SUM(input_wh), 0) AS in_wh,
                          COALESCE(SUM({self._grid_sql(device_sn)}), 0) AS grid_wh,
                          COALESCE(SUM(solar_charge_diverted_wh), 0) AS div_wh,
                          MAX(last_solar_w) AS peak_sol_w,
                          MAX(last_output_w) AS peak_out_w,
                          MIN(last_battery_pct) AS min_soc,
                          MAX(last_battery_pct) AS max_soc
                     FROM samples
                    WHERE device_sn = ? AND bucket >= ?
                    GROUP BY d
                    ORDER BY d ASC""",
                (int(tz_offset_s), device_sn, since),
            ).fetchall()
        return [
            {"date": r[0],
             "solar_kwh": round(r[1] / 1000.0, 2),
             "consumed_kwh": round(r[2] / 1000.0, 2),
             "charged_kwh": round(r[3] / 1000.0, 2),
             "grid_kwh": round(r[4] / 1000.0, 2),
             "diverted_kwh": round(r[5] / 1000.0, 2),
             "peak_solar_w": int(r[6] or 0),
             "peak_output_w": int(r[7] or 0),
             "min_soc": int(r[8]) if r[8] is not None else None,
             "max_soc": int(r[9]) if r[9] is not None else None}
            for r in rows
        ]

    def _packs_in_target_range(self, c, device_sn: str,
                               rows: list,
                               main_wh: int | None,
                               pack_wh: int | None,
                               ) -> tuple[dict[int, list[float]], list[int]]:
        """Bulk-fetch every pack snapshot whose ts overlaps any prediction
        target in `rows` (±30min). Returns (packs_by_ts, sorted_ts) for
        bisect-based closest-snapshot lookup. Empty when capacities aren't
        passed or no rows have main SOC available."""
        if not (main_wh and pack_wh and rows):
            return {}, []
        targets = [r[1] for r in rows if r[3] is not None]
        if not targets:
            return {}, []
        t_min = min(targets) - 1800
        t_max = max(targets) + 1800
        pack_rows = c.execute(
            """SELECT ts, soc_pct FROM battery_packs
                WHERE parent_sn = ?
                  AND ts >= ? AND ts < ?
                  AND soc_pct IS NOT NULL""",
            (device_sn, t_min, t_max),
        ).fetchall()
        packs_by_ts: dict[int, list[float]] = {}
        for ts, soc in pack_rows:
            packs_by_ts.setdefault(int(ts), []).append(float(soc))
        return packs_by_ts, sorted(packs_by_ts)

    # ---------- weather observations (GHI + cloud cover history) ----------
    def upsert_weather_observations(self, rows: list[dict]) -> int:
        """Bulk-write weather observations. Each row is {ts, ghi_w_m2,
        cloud_cover_pct, direct_w_m2, diffuse_w_m2, model}. Once we've
        recorded a value for a given hour we don't overwrite it (Open-Meteo's
        historical re-analysis can shift a tiny bit and we'd rather have
        the value we saw at observation time). The one exception: an hour
        stored before the direct/diffuse split existed gets the split
        filled in, so the solar fit has history to learn from at once. The
        source model is the first write's: it names where the GHI came from."""
        if not rows:
            return 0
        prepared = [
            (int(r["ts"]),
             float(r.get("ghi_w_m2") or 0),
             float(r["cloud_cover_pct"]) if r.get("cloud_cover_pct") is not None else None,
             _opt_float(r.get("direct_w_m2")), _opt_float(r.get("diffuse_w_m2")),
             r.get("model") or None)
            for r in rows if r.get("ts")
        ]
        if not prepared:
            return 0
        with self._conn() as c:
            c.executemany(
                """INSERT INTO weather_observations
                       (ts, ghi_w_m2, cloud_cover_pct, direct_w_m2, diffuse_w_m2, model)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(ts) DO UPDATE SET
                       direct_w_m2 = excluded.direct_w_m2,
                       diffuse_w_m2 = excluded.diffuse_w_m2
                   WHERE weather_observations.direct_w_m2 IS NULL
                     AND excluded.direct_w_m2 IS NOT NULL""",
                prepared,
            )
        return len(prepared)

    def list_weather_observations(self, since_ts: int = 0,
                                  limit: int = 24 * 30) -> list[dict]:
        """Past hourly weather observations, oldest first. since_ts=0
        returns everything stored."""
        with self._conn() as c:
            rows = c.execute(
                """SELECT ts, ghi_w_m2, cloud_cover_pct, direct_w_m2, diffuse_w_m2, model
                     FROM weather_observations
                    WHERE ts >= ?
                    ORDER BY ts ASC
                    LIMIT ?""",
                (int(since_ts), int(limit)),
            ).fetchall()
        return [_weather_row(r, r[5]) for r in rows]

    def last_battery_full_ts(self, device_sn: str, full_pct: int = 100,
                             lookback_days: int = 365) -> int | None:
        """Most recent sample bucket where the MAIN unit reported at
        least `full_pct` percent. Drives the pack-balance scheduler:
        older than balance_every_days (or absent) → the solar-charge
        controller holds diversion OFF so surplus can push the rig to a
        genuine full charge. Bounded lookback keeps the scan cheap on
        the (device_sn, bucket) index."""
        since = int(time.time()) - int(lookback_days) * 86400
        with self._conn() as c:
            r = c.execute(
                """SELECT MAX(bucket) FROM samples
                    WHERE device_sn = ? AND bucket >= ?
                      AND last_battery_pct >= ?""",
                (device_sn, since, int(full_pct)),
            ).fetchone()
        return int(r[0]) if r and r[0] is not None else None

    def full_charge_evidence(self, device_sn: str, since_ts: float,
                             until_ts: float) -> dict[str, list]:
        """What full_charge.full_moments needs to find full charges in
        [since_ts, until_ts]: the minutes in which the main unit read 99% or
        more with all the unit took in (grid and sun: while the sun fills the
        battery the grid input falls, but the BMS has not finished), the pack
        readings around them plus each pack's last reading in the week
        before, and the spans in which grid charging was on. Only the
        stretches around those minutes are read, so a year of history stays
        cheap; callers scan only new rows after the first time."""
        import full_charge

        pad = 3600
        with self._conn() as c:
            minutes = [tuple(row) for row in c.execute(
                """SELECT bucket, last_battery_pct,
                          CASE WHEN last_input_w IS NULL AND last_ac_input_w IS NULL THEN NULL
                               ELSE MAX(COALESCE(last_input_w, 0),
                                        COALESCE(last_ac_input_w, 0) + COALESCE(last_solar_w, 0))
                          END
                     FROM samples
                    WHERE device_sn = ? AND bucket >= ? AND bucket <= ?
                      AND last_battery_pct >= 99
                    ORDER BY bucket""",
                (device_sn, int(since_ts), int(until_ts)),
            ).fetchall()]
            if not minutes:
                return {"minutes": [], "packs": [], "grid_on": []}
            stretches: list[list[int]] = []
            for bucket, *_rest in minutes:
                if stretches and bucket - stretches[-1][1] <= 2 * pad:
                    stretches[-1][1] = bucket
                else:
                    stretches.append([bucket, bucket])
            packs: list[tuple] = []
            commands: list[tuple] = []
            loaded_until = None
            for index, (start, end) in enumerate(stretches):
                # Each pack's last word before the stretch says which packs
                # the device has, so a gap in pack data never makes the main
                # unit alone "full". Rows up to the previous stretch's end
                # are loaded already.
                since = start - pad - full_charge.PACK_MEMORY_S
                packs += [tuple(row) for row in c.execute(
                    """SELECT MAX(ts), pack_sn, soc_pct FROM battery_packs
                        WHERE parent_sn = ? AND ts > ? AND ts < ?
                        GROUP BY pack_sn""",
                    (device_sn, since if loaded_until is None else max(since, loaded_until), start - pad),
                ).fetchall()]
                loaded_until = end + pad
                packs += [tuple(row) for row in c.execute(
                    """SELECT ts, pack_sn, soc_pct FROM battery_packs
                        WHERE parent_sn = ? AND ts >= ? AND ts <= ?""",
                    (device_sn, start - pad, end + pad),
                ).fetchall()]
                # Executed ONs, and every OFF decision (executed or not, a
                # laundry hold included) in and just before the stretch; for
                # the last stretch up to until_ts, so whether grid charging
                # is still on then is known (the charger's draw is carried
                # to the next scan while it is: open_draw_ts) even when the
                # main unit has dipped below 99% since.
                last = until_ts if index == len(stretches) - 1 else end + 60
                commands += [tuple(row) for row in c.execute(
                    """SELECT decided_at, action FROM smart_charge_decisions
                        WHERE device_sn = ? AND mode = 'active'
                          AND ((action = 'on' AND executed = 1) OR action = 'off')
                          AND decided_at >= ? AND decided_at <= ?
                        ORDER BY decided_at""",
                    (device_sn, start - full_charge.GRID_ON_FRESH_S, last),
                ).fetchall()]
        return {"minutes": minutes, "packs": packs,
                "grid_on": full_charge.grid_on_spans(commands)}

    # ---------- last-good weather forecast (future hours) ----------
    def replace_weather_forecast(self, rows: list[dict], fetched_at: int) -> int:
        """Store the latest forecast (future hourly GHI + cloud), replacing
        any prior. Served as the last-good forecast when the live API is
        unreachable. Each row is {ts, ghi_w_m2, cloud_cover_pct,
        direct_w_m2, diffuse_w_m2, model}."""
        prepared = [
            (int(r["ts"]),
             float(r.get("ghi_w_m2") or 0),
             float(r["cloud_cover_pct"]) if r.get("cloud_cover_pct") is not None else None,
             _opt_float(r.get("direct_w_m2")), _opt_float(r.get("diffuse_w_m2")),
             int(fetched_at), r.get("model") or None)
            for r in rows if r.get("ts")
        ]
        with self._conn() as c:
            c.execute("DELETE FROM weather_forecast")
            if prepared:
                c.executemany(
                    """INSERT OR REPLACE INTO weather_forecast
                           (ts, ghi_w_m2, cloud_cover_pct, direct_w_m2, diffuse_w_m2, fetched_at, model)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    prepared,
                )
        return len(prepared)

    def get_weather_forecast(self, since_ts: int = 0) -> tuple[list[dict], int]:
        """Return (rows, fetched_at) for the stored forecast at ts >= since_ts,
        oldest first. fetched_at is 0 when the table is empty."""
        with self._conn() as c:
            rows = c.execute(
                """SELECT ts, ghi_w_m2, cloud_cover_pct, direct_w_m2, diffuse_w_m2, fetched_at, model
                     FROM weather_forecast
                    WHERE ts >= ?
                    ORDER BY ts ASC""",
                (int(since_ts),),
            ).fetchall()
        if not rows:
            return [], 0
        fetched_at = int(rows[0][5] or 0)
        return [_weather_row(r, r[6]) for r in rows], fetched_at

    # ---------- per-expansion-battery state ----------
    def record_battery_packs(self, parent_sn: str, packs: list[dict],
                             ts: int | None = None, *,
                             source_ts: float | None = None,
                             source: str | None = None) -> int:
        """Persist a snapshot of every expansion battery for the daily
        learning job. Each pack dict comes from cloud_client.fetch_battery_packs
        (raw cloud field names: rb=SOC, ip=input W, op=output W, it=temp,
        ec=error). Returns count of rows written."""
        if not parent_sn or not packs:
            return 0
        ts = int(ts if ts is not None else time.time())
        prepared: list[tuple] = []
        for p in packs:
            pack_sn = str(p.get("deviceSn") or "").strip()
            if not pack_sn:
                continue
            prepared.append((
                ts, parent_sn, pack_sn,
                int(p.get("deviceOrder") or 0),
                _nullable_float(p.get("rb")),
                _nullable_float(p.get("ip")),
                _nullable_float(p.get("op")),
                _nullable_float(p.get("it")),
                int(p.get("ec") or 0),
                source_ts, source,
            ))
        if not prepared:
            return 0
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if overlaps(c, parent_sn, ts, ts + 1):
                return 0
            c.executemany(
                """INSERT OR REPLACE INTO battery_packs
                       (ts, parent_sn, pack_sn, device_order,
                        soc_pct, input_w, output_w, internal_temp_c, error_code,
                        source_ts, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                prepared,
            )
        return len(prepared)

    def pack_snapshot_summary(self, parent_sn: str,
                              since_ts: int) -> dict[str, Any]:
        """Cheap health-check on the battery_packs join used to compute
        system_soc. Returns counts since `since_ts`:
          - n_pack_snapshots: number of rows in battery_packs
          - distinct_packs_seen: number of distinct pack_sns
          - distinct_orders_seen: number of distinct device_orders
          - latest_ts: most recent snapshot epoch (None if no rows)
        Used by /api/diagnostics/row_soc to show per-device pack health."""
        if not parent_sn:
            return {"n_pack_snapshots": 0, "distinct_packs_seen": 0,
                    "distinct_orders_seen": 0, "latest_ts": None}
        with self._conn() as c:
            row = c.execute(
                """SELECT COUNT(*) AS n,
                          COUNT(DISTINCT pack_sn) AS d_packs,
                          COUNT(DISTINCT device_order) AS d_orders,
                          MAX(ts) AS latest
                     FROM battery_packs
                    WHERE parent_sn = ? AND ts >= ?""",
                (parent_sn, int(since_ts)),
            ).fetchone()
        return {
            "n_pack_snapshots": int(row[0] or 0),
            "distinct_packs_seen": int(row[1] or 0),
            "distinct_orders_seen": int(row[2] or 0),
            "latest_ts": int(row[3]) if row[3] is not None else None,
        }

    def battery_pack_history(self, parent_sn: str, start_ts: int, end_ts: int,
                             limit: int = 500) -> dict:
        """Keep all packs together; the cap counts simultaneous snapshots."""
        params = (parent_sn, int(start_ts), int(end_ts))
        with self._conn() as connection:
            count = connection.execute(
                "SELECT COUNT(DISTINCT ts) FROM battery_packs "
                "WHERE parent_sn=? AND ts>=? AND ts<?", params,
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT ts, pack_sn, device_order, soc_pct, input_w, output_w, "
                "error_code, source_ts, source FROM battery_packs "
                "WHERE parent_sn=? AND ts IN ("
                "SELECT DISTINCT ts FROM battery_packs "
                "WHERE parent_sn=? AND ts>=? AND ts<? ORDER BY ts LIMIT ?) "
                "ORDER BY ts, device_order, pack_sn",
                (parent_sn, *params, max(1, int(limit))),
            ).fetchall()
        snapshots = {}
        for row in rows:
            pack = dict(row)
            timestamp = pack.pop("ts")
            snapshots.setdefault(timestamp, {"ts": timestamp, "packs": []})["packs"].append(pack)
        result = list(snapshots.values())
        return {"rows": result, "row_count": count,
                "returned_rows": len(result), "truncated": count > len(result)}

    def latest_battery_packs(self, parent_sn: str) -> list[dict]:
        """Most recent snapshot of all packs for a given main device. Returns
        rows ordered by device_order so the UI renders them in app order."""
        if not parent_sn:
            return []
        with self._conn() as c:
            latest_ts_row = c.execute(
                "SELECT MAX(ts) FROM battery_packs WHERE parent_sn = ?",
                (parent_sn,),
            ).fetchone()
            if not latest_ts_row or latest_ts_row[0] is None:
                return []
            rows = c.execute(
                """SELECT ts, pack_sn, device_order, soc_pct, input_w,
                          output_w, internal_temp_c, error_code, source_ts, source
                     FROM battery_packs
                    WHERE parent_sn = ? AND ts = ?
                    ORDER BY device_order""",
                (parent_sn, int(latest_ts_row[0])),
            ).fetchall()
        return [
            {"ts": r[0], "pack_sn": r[1], "device_order": r[2],
             "soc_pct": r[3], "input_w": r[4], "output_w": r[5],
             "internal_temp_c": r[6], "error_code": r[7],
             "source_ts": r[8], "source": r[9]}
            for r in rows
        ]

    # ---------- daily solar summary (sunset/sunrise predicted vs actual) ----------
    def upsert_daily_summary(self, *, device_sn: str, local_date: str,
                             sunset_ts: int | None,
                             sunrise_ts: int | None,
                             predicted_sunset_soc_pct: float | None = None,
                             actual_sunset_soc_pct: float | None = None,
                             predicted_sunrise_soc_pct: float | None = None,
                             actual_sunrise_soc_pct: float | None = None) -> None:
        """Update rolling estimates without overwriting the sunset snapshot.

        Capture the first new sunrise prediction within 15 minutes after
        the forecast's sunset boundary, including its original target and
        exact creation time. Late estimates and actual-only writes cannot
        masquerade as an original forecast. None preserves existing values.
        """
        if not device_sn or not local_date:
            return
        now = int(time.time())
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            writing_predictions = (predicted_sunset_soc_pct is not None
                                   or predicted_sunrise_soc_pct is not None)
            if writing_predictions and overlaps(c, device_sn, now, now + 1):
                return
            existing = c.execute(
                """SELECT sunset_ts, sunrise_ts,
                          predicted_sunset_soc_pct, actual_sunset_soc_pct,
                          predicted_sunrise_soc_pct, actual_sunrise_soc_pct,
                          predictions_made_at
                     FROM daily_solar_summary
                    WHERE date = ? AND device_sn = ?""",
                (local_date, device_sn),
            ).fetchone()
            # Bump predictions_made_at ONLY when at least one predicted_*
            # value is non-None — backfill_daily_actuals passes None for
            # predicted_* and shouldn't make stale rows look fresh.
            writing_predictions = (predicted_sunset_soc_pct is not None
                                   or predicted_sunrise_soc_pct is not None)
            sunset_target = sunset_ts if sunset_ts is not None else existing[0] if existing else None
            sunrise_target = sunrise_ts if sunrise_ts is not None else existing[1] if existing else None
            if sunset_target is not None and overlaps(c, device_sn, sunset_target - 1800, sunset_target + 1800):
                actual_sunset_soc_pct = None
            if sunrise_target is not None and overlaps(c, device_sn, sunrise_target - 1800, sunrise_target + 1800):
                actual_sunrise_soc_pct = None
            if existing:
                merged = (
                    sunset_ts if sunset_ts is not None else existing[0],
                    sunrise_ts if sunrise_ts is not None else existing[1],
                    predicted_sunset_soc_pct if predicted_sunset_soc_pct is not None else existing[2],
                    actual_sunset_soc_pct if actual_sunset_soc_pct is not None else existing[3],
                    predicted_sunrise_soc_pct if predicted_sunrise_soc_pct is not None else existing[4],
                    actual_sunrise_soc_pct if actual_sunrise_soc_pct is not None else existing[5],
                )
                predictions_made_at = (now if writing_predictions
                                       else existing[6])
                c.execute(
                    """UPDATE daily_solar_summary
                          SET sunset_ts = ?, sunrise_ts = ?,
                              predicted_sunset_soc_pct = ?,
                              actual_sunset_soc_pct = ?,
                              predicted_sunrise_soc_pct = ?,
                              actual_sunrise_soc_pct = ?,
                              updated_at = ?,
                              predictions_made_at = ?
                        WHERE date = ? AND device_sn = ?""",
                    (*merged, now, predictions_made_at,
                     local_date, device_sn),
                )
            else:
                c.execute(
                    """INSERT INTO daily_solar_summary
                           (date, device_sn, sunset_ts, sunrise_ts,
                            predicted_sunset_soc_pct, actual_sunset_soc_pct,
                            predicted_sunrise_soc_pct, actual_sunrise_soc_pct,
                            updated_at, predictions_made_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (local_date, device_sn, sunset_ts, sunrise_ts,
                     predicted_sunset_soc_pct, actual_sunset_soc_pct,
                     predicted_sunrise_soc_pct, actual_sunrise_soc_pct,
                     now, now if writing_predictions else None),
                )
            if predicted_sunrise_soc_pct is not None:
                c.execute(
                    """UPDATE daily_solar_summary
                          SET sunset_forecast_soc_pct = ?,
                              sunset_forecast_made_at = ?,
                              sunset_forecast_sunrise_ts = sunrise_ts
                        WHERE date = ? AND device_sn = ?
                          AND sunset_forecast_made_at IS NULL
                          AND sunset_ts BETWEEN ? AND ?
                          AND sunrise_ts > ?""",
                    (predicted_sunrise_soc_pct, now, local_date, device_sn,
                     now - SUNSET_FORECAST_CAPTURE_WINDOW_S, now, now),
                )

    def sunset_forecast_due(self, device_sn: str) -> bool:
        """Whether a ready daytime row needs its sunset snapshot now."""
        now = int(time.time())
        with self._conn() as c:
            return c.execute(
                """SELECT 1 FROM daily_solar_summary
                    WHERE device_sn = ? AND sunset_forecast_made_at IS NULL
                      AND sunset_ts BETWEEN ? AND ? AND sunrise_ts > ?
                    LIMIT 1""",
                (device_sn, now - SUNSET_FORECAST_CAPTURE_WINDOW_S, now, now),
            ).fetchone() is not None

    def backfill_daily_actuals(self, device_sn: str, *,
                               days: int = 14,
                               main_capacity_wh: int | None = None,
                               pack_capacity_wh: int | None = None) -> int:
        """Fill recent missing actuals from the samples + battery_packs join.

        Sunset-snapshot accuracy uses the immutable target, even if later
        weather updates move sunrise. Wait for its full +/-30-minute
        observation window before finalizing that measurement.

        Returns the count of values filled, including snapshot actuals.
        Idempotent — re-running over already-filled rows is a no-op.
        """
        if not device_sn:
            return 0
        from datetime import datetime, timedelta, timezone
        cutoff_date = (
            datetime.now(timezone.utc) - timedelta(days=days)
        ).strftime("%Y-%m-%d")
        now = int(time.time())
        with self._conn() as c:
            rows = c.execute(
                """SELECT date, sunset_ts, sunrise_ts,
                          actual_sunset_soc_pct, actual_sunrise_soc_pct,
                          sunset_forecast_sunrise_ts, sunset_forecast_actual_soc_pct
                     FROM daily_solar_summary
                    WHERE device_sn = ?
                      AND date >= ?
                      AND ((actual_sunset_soc_pct IS NULL AND sunset_ts IS NOT NULL
                            AND sunset_ts <= ?)
                        OR (actual_sunrise_soc_pct IS NULL AND sunrise_ts IS NOT NULL
                            AND sunrise_ts <= ?)
                        OR (sunset_forecast_actual_soc_pct IS NULL
                            AND sunset_forecast_sunrise_ts IS NOT NULL
                            AND sunset_forecast_sunrise_ts <= ?))""",
                (device_sn, cutoff_date, now, now, now - 1800),
            ).fetchall()
        filled = 0
        for (date, sunset_ts, sunrise_ts, act_sunset, act_sunrise,
             snapshot_target, snapshot_actual) in rows:
            fill_sunset: float | None = None
            fill_sunrise: float | None = None
            if act_sunset is None and sunset_ts and sunset_ts <= now:
                fill_sunset = self.system_soc_at(
                    device_sn, int(sunset_ts),
                    main_capacity_wh=main_capacity_wh,
                    pack_capacity_wh=pack_capacity_wh,
                )
            if act_sunrise is None and sunrise_ts and sunrise_ts <= now:
                fill_sunrise = self.system_soc_at(
                    device_sn, int(sunrise_ts),
                    main_capacity_wh=main_capacity_wh,
                    pack_capacity_wh=pack_capacity_wh,
                )
            if fill_sunset is not None or fill_sunrise is not None:
                self.upsert_daily_summary(
                    device_sn=device_sn, local_date=date,
                    sunset_ts=None, sunrise_ts=None,
                    actual_sunset_soc_pct=fill_sunset,
                    actual_sunrise_soc_pct=fill_sunrise,
                )
            if fill_sunset is not None:
                filled += 1
            if fill_sunrise is not None:
                filled += 1
            if (snapshot_actual is None and snapshot_target is not None
                    and snapshot_target <= now - 1800):
                actual = self.system_soc_at(
                    device_sn, int(snapshot_target),
                    main_capacity_wh=main_capacity_wh, pack_capacity_wh=pack_capacity_wh,
                )
                if actual is not None:
                    with self._conn() as c:
                        result = c.execute(
                            """UPDATE daily_solar_summary
                                  SET sunset_forecast_actual_soc_pct = ?, updated_at = ?
                                WHERE date = ? AND device_sn = ?
                                  AND sunset_forecast_sunrise_ts = ?
                                  AND sunset_forecast_actual_soc_pct IS NULL
                                  AND NOT EXISTS (
                                      SELECT 1 FROM measurement_incidents
                                       WHERE device_sn=? AND status='quarantined'
                                         AND start_ts<? AND end_ts>?)""",
                            (actual, now, date, device_sn, snapshot_target,
                             device_sn, snapshot_target + 1800, snapshot_target - 1800),
                        )
                        filled += result.rowcount
        return filled

    def list_daily_summary(self, device_sn: str, days: int = 30) -> list[dict]:
        """Most recent N daily rows for a device, newest first.

        Filter is on the row's `date` column (lexicographic on YYYY-MM-DD,
        which sorts correctly), NOT on `updated_at`. Otherwise the
        backfill bumping updated_at on every tick would defeat the
        windowing — all rows would always look 'recent' and the
        Forecast tab's days dropdown would appear stuck."""
        from datetime import datetime, timedelta, timezone
        cutoff_date = (
            datetime.now(timezone.utc) - timedelta(days=days)
        ).strftime("%Y-%m-%d")
        with self._conn() as c:
            rows = c.execute(
                """SELECT date, sunset_ts, sunrise_ts,
                          predicted_sunset_soc_pct, actual_sunset_soc_pct,
                          predicted_sunrise_soc_pct, actual_sunrise_soc_pct,
                          updated_at, predictions_made_at,
                          sunset_forecast_soc_pct, sunset_forecast_made_at,
                          sunset_forecast_sunrise_ts, sunset_forecast_actual_soc_pct
                     FROM daily_solar_summary
                    WHERE device_sn = ?
                      AND date >= ?
                    ORDER BY date DESC""",
                (device_sn, cutoff_date),
            ).fetchall()
        return [
            {"date": r[0], "sunset_ts": r[1], "sunrise_ts": r[2],
             "predicted_sunset_soc_pct": r[3], "actual_sunset_soc_pct": r[4],
             "predicted_sunrise_soc_pct": r[5], "actual_sunrise_soc_pct": r[6],
             "sunset_error_pp": (r[4] - r[3])
                                if r[3] is not None and r[4] is not None else None,
             "sunrise_error_pp": (r[6] - r[5])
                                 if r[5] is not None and r[6] is not None else None,
             "updated_at": r[7],
             "predictions_made_at": r[8],
             "sunset_forecast_soc_pct": r[9],
             "sunset_forecast_made_at": r[10],
             "sunset_forecast_sunrise_ts": r[11],
             "sunset_forecast_actual_soc_pct": r[12],
             "sunset_forecast_error_pp": (r[12] - r[9])
                 if r[9] is not None and r[12] is not None else None}
            for r in rows
        ]

    def actual_soc_at(self, device_sn: str, ts: int,
                      window_s: int = 1800) -> float | None:
        """Main-only average last_battery_pct in the ±window around `ts`.
        Most callers should use `system_soc_at()` instead so the actual
        matches the predicted (which is system-weighted). Kept as a
        primitive: `system_soc_at()` calls it internally."""
        with self._conn() as c:
            if overlaps(c, device_sn, ts - window_s, ts + window_s):
                return None
            row = c.execute(
                """SELECT AVG(last_battery_pct)
                     FROM samples
                    WHERE device_sn = ?
                      AND bucket >= ?
                      AND bucket <  ?
                      AND last_battery_pct IS NOT NULL""",
                (device_sn, ts - window_s, ts + window_s),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def system_soc_at(self, device_sn: str, ts: int, *,
                      main_capacity_wh: int | None = None,
                      pack_capacity_wh: int | None = None,
                      window_s: int = 1800) -> float | None:
        """Capacity-weighted system SOC at `ts` (main + expansion packs).
        Joins `samples.last_battery_pct` with the closest `battery_packs`
        snapshot in the ±window. Returns main-only when capacities aren't
        passed or no pack snapshot is available — single-unit devices and
        pre-pack-recording history degenerate to the main-only behavior."""
        main_soc = self.actual_soc_at(device_sn, ts, window_s=window_s)
        if main_soc is None:
            return None
        if not (main_capacity_wh and pack_capacity_wh):
            return main_soc
        with self._conn() as c:
            pack_rows = c.execute(
                """SELECT ts, soc_pct FROM battery_packs
                    WHERE parent_sn = ?
                      AND ts >= ? AND ts < ?
                      AND soc_pct IS NOT NULL""",
                (device_sn, ts - window_s, ts + window_s),
            ).fetchall()
        if not pack_rows:
            return main_soc
        packs_by_ts: dict[int, list[float]] = {}
        for pack_ts, soc in pack_rows:
            packs_by_ts.setdefault(int(pack_ts), []).append(float(soc))
        return _capacity_weighted_soc(
            main_soc, ts, packs_by_ts, sorted(packs_by_ts),
            main_capacity_wh, pack_capacity_wh, window_s,
        )

    # ---------- algorithm suggestions (Claude advisor) ----------
    def insert_suggestion(self, *, device_sn: str | None, kind: str,
                          target: str | None, current_value: Any,
                          proposed_value: Any, reasoning: str,
                          confidence: str | None,
                          severity: str | None) -> int:
        """Persist a new advisor-generated suggestion. Returns the row id
        so the API can hand it back for apply/dismiss actions. Suggestions
        always start as `pending`; the user (or an expiry sweeper) flips
        them to applied/dismissed."""
        import json as _json
        with self._conn() as c:
            cur = c.execute(
                """INSERT INTO algorithm_suggestions
                       (created_at, device_sn, kind, target,
                        current_value, proposed_value, reasoning,
                        confidence, severity, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
                (int(time.time()), device_sn, kind, target,
                 _json.dumps(current_value) if current_value is not None else None,
                 _json.dumps(proposed_value) if proposed_value is not None else None,
                 reasoning, confidence, severity),
            )
            return int(cur.lastrowid or 0)

    def list_suggestions(self, *, device_sn: str | None = None,
                         status: str | None = None,
                         limit: int = 50) -> list[dict]:
        """Return suggestions ordered newest-first. Filters by device_sn
        if provided (NULL device_sn = global suggestions are always
        included regardless of filter), and by status if provided."""
        import json as _json
        clauses: list[str] = []
        params: list = []
        if device_sn:
            clauses.append("(device_sn = ? OR device_sn IS NULL)")
            params.append(device_sn)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT id, created_at, device_sn, kind, target,
                          current_value, proposed_value, reasoning,
                          confidence, severity, status, decided_at, decided_by
                     FROM algorithm_suggestions
                     {where}
                     ORDER BY created_at DESC
                     LIMIT ?""",
                params,
            ).fetchall()

        def _decode(v):
            if v is None:
                return None
            try:
                return _json.loads(v)
            except Exception:
                return v
        return [
            {"id": r[0], "created_at": r[1], "device_sn": r[2],
             "kind": r[3], "target": r[4],
             "current_value": _decode(r[5]),
             "proposed_value": _decode(r[6]),
             "reasoning": r[7], "confidence": r[8], "severity": r[9],
             "status": r[10], "decided_at": r[11], "decided_by": r[12]}
            for r in rows
        ]

    def get_suggestion(self, suggestion_id: int) -> dict | None:
        rows = self.list_suggestions(limit=10000)
        return next((r for r in rows if r["id"] == suggestion_id), None)

    def update_suggestion_status(self, suggestion_id: int, status: str,
                                 decided_by: str = "user") -> bool:
        with self._conn() as c:
            cur = c.execute(
                """UPDATE algorithm_suggestions
                      SET status = ?, decided_at = ?, decided_by = ?
                    WHERE id = ?""",
                (status, int(time.time()), decided_by, suggestion_id),
            )
            return cur.rowcount > 0

    def record_change(self, *, suggestion_id: int | None, device_sn: str | None,
                      target: str, old_value: Any, new_value: Any,
                      reasoning: str | None = None) -> int:
        import json as _json
        with self._conn() as c:
            cur = c.execute(
                """INSERT INTO algorithm_changes
                       (suggestion_id, applied_at, device_sn, target,
                        old_value, new_value, reasoning)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (suggestion_id, int(time.time()), device_sn, target,
                 _json.dumps(old_value) if old_value is not None else None,
                 _json.dumps(new_value) if new_value is not None else None,
                 reasoning),
            )
            return int(cur.lastrowid or 0)

    def list_changes(self, device_sn: str | None = None,
                     limit: int = 50) -> list[dict]:
        import json as _json
        params: list = []
        where = ""
        if device_sn:
            where = " WHERE (device_sn = ? OR device_sn IS NULL)"
            params.append(device_sn)
        params.append(limit)
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT id, suggestion_id, applied_at, device_sn,
                          target, old_value, new_value, reasoning
                     FROM algorithm_changes{where}
                     ORDER BY applied_at DESC
                     LIMIT ?""",
                params,
            ).fetchall()
        def _decode(v):
            if v is None:
                return None
            try:
                return _json.loads(v)
            except Exception:
                return v
        return [
            {"id": r[0], "suggestion_id": r[1], "applied_at": r[2],
             "device_sn": r[3], "target": r[4],
             "old_value": _decode(r[5]), "new_value": _decode(r[6]),
             "reasoning": r[7]}
            for r in rows
        ]

    # ---------- device_params ----------
    def set_device_param(self, device_sn: str, key: str, value: float | None, *,
                          source: str, n_samples: int | None = None,
                          confidence: str | None = None,
                          note: str | None = None) -> None:
        """Upsert a per-device parameter. `source` records the resolution
        ladder rung that produced the value: 'user' | 'fit' | 'probe' |
        'catalog' | 'default'. The resolver in server.py decides which
        source wins on read."""
        if not device_sn or not key:
            return
        with self._conn() as c:
            c.execute(
                """INSERT INTO device_params
                       (device_sn, key, value, source, n_samples,
                        confidence, note, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(device_sn, key) DO UPDATE SET
                     value = excluded.value,
                     source = excluded.source,
                     n_samples = excluded.n_samples,
                     confidence = excluded.confidence,
                     note = excluded.note,
                     updated_at = excluded.updated_at""",
                (device_sn, key,
                 None if value is None else float(value),
                 source, n_samples, confidence, note,
                 int(time.time())),
            )

    def get_device_param(self, device_sn: str, key: str) -> dict | None:
        if not device_sn or not key:
            return None
        with self._conn() as c:
            row = c.execute(
                """SELECT value, source, n_samples, confidence, note, updated_at
                     FROM device_params
                    WHERE device_sn = ? AND key = ?""",
                (device_sn, key),
            ).fetchone()
        if not row:
            return None
        return {"value": row[0], "source": row[1], "n_samples": row[2],
                "confidence": row[3], "note": row[4], "updated_at": row[5]}

    def list_device_params(self, device_sn: str) -> list[dict]:
        if not device_sn:
            return []
        with self._conn() as c:
            rows = c.execute(
                """SELECT key, value, source, n_samples, confidence,
                          note, updated_at
                     FROM device_params
                    WHERE device_sn = ?
                    ORDER BY key""",
                (device_sn,),
            ).fetchall()
        return [{"key": r[0], "value": r[1], "source": r[2],
                 "n_samples": r[3], "confidence": r[4], "note": r[5],
                 "updated_at": r[6]} for r in rows]

    def clear_device_param(self, device_sn: str, key: str) -> None:
        """Remove a stored param so the resolver falls through to the
        next ladder step. Used when the user clicks 'reset to auto-fit'
        after a manual override."""
        with self._conn() as c:
            c.execute(
                "DELETE FROM device_params WHERE device_sn = ? AND key = ?",
                (device_sn, key),
            )

    def expire_old_suggestions(self, max_age_s: int = 7 * 86400) -> int:
        """Auto-dismiss pending suggestions older than max_age_s. Run
        from the daily review job so stale advice doesn't pile up."""
        cutoff = int(time.time()) - max_age_s
        with self._conn() as c:
            cur = c.execute(
                """UPDATE algorithm_suggestions
                      SET status = 'dismissed', decided_at = ?, decided_by = 'auto-expired'
                    WHERE status = 'pending' AND created_at < ?""",
                (int(time.time()), cutoff),
            )
            return cur.rowcount

    def planning_evidence(self, device_sn: str, *, now_ts: float,
                          cumulative_window_s: int = 7200) -> PlanningEvidence:
        """Bounded, device-scoped completed power minutes plus a ~20-minute SOC
        anchor (short reconciliation) and a ~2-hour anchor (cumulative)."""
        end = int(now_ts // 60 * 60)
        long_s = int(cumulative_window_s)
        slack = long_s // 4

        def anchor(connection, target: float, lo: float, hi: float):
            row = connection.execute(
                "SELECT input_snapshot_json FROM smart_charge_decisions "
                "WHERE device_sn=? AND decided_at BETWEEN ? AND ? "
                "AND input_snapshot_json IS NOT NULL ORDER BY ABS(decided_at-?) LIMIT 1",
                (device_sn, int(lo), int(hi), int(target)),
            ).fetchone()
            return json.loads(row[0]) if row else None

        with self._conn() as connection:
            power = connection.execute(
                "SELECT bucket,output_wh,solar_wh,ac_input_wh,last_source_ts,sample_count "
                "FROM samples WHERE device_sn=? AND bucket>=? AND bucket<? ORDER BY bucket",
                (device_sn, end - (long_s + slack) - 120, end),
            ).fetchall()
            previous = anchor(connection, now_ts - 1200, now_ts - 1800, now_ts - 900)
            cumulative = anchor(connection, now_ts - long_s,
                                now_ts - long_s - slack, now_ts - long_s + slack)
        rows = [dict(zip(("bucket", "output_wh", "solar_wh", "ac_input_wh",
                          "last_source_ts", "sample_count"), row, strict=True)) for row in power]
        return {
            "power": [row for row in rows if row["bucket"] >= end - 32 * 60],
            "previous_inputs": previous,
            "cumulative_power": rows,
            "cumulative_previous_inputs": cumulative,
        }

    def history(self, device_sn: str, hours: int = 24,
                bucket_s: int = 600,
                main_capacity_wh: int | None = None,
                pack_capacity_wh: int | None = None, *,
                include_calibration: bool = False,
                until_ts: float | None = None) -> list[dict]:
        """Time-bucketed history. bucket_s controls aggregation granularity:
           600 (10min) for 24h view, 3600 (1h) for 7d, 86400 (1d) for 30d.

        When both `main_capacity_wh` and `pack_capacity_wh` are provided,
        each row also gets a `system_soc` field — the capacity-weighted
        SOC across main + every expansion pack at that bucket's
        timestamp (using the closest battery_packs snapshot within
        ±30 min). Multi-pack rigs need this: `battery_pct` from the
        cloud is the MAIN unit's SOC only, and the main pack drains
        4-6× faster than the system before BMS rebalances. Slope-based
        fits in forecaster (drain model, charge efficiency, inverter
        overhead) that compute drain via `soc_drop × system_capacity`
        will over-attribute drain by the pack ratio if they walk
        `battery_pct`. With `system_soc` available they walk that
        instead. Single-unit devices and back-compat callers (no
        capacity hints) keep the prior behavior; `system_soc` is
        omitted from those rows.

        include_calibration annotates hourly rows using receipt-aware
        minute energy and synchronized pack snapshots. until_ts bounds
        all evidence for causal replay; incomplete hours cannot train loads.
        """
        as_of = int(time.time() if until_ts is None else until_ts)
        since = as_of - hours * 3600
        upper_bound = as_of if include_calibration or until_ts is not None else 2**63 - 1
        bucket_s = max(BUCKET_S, int(bucket_s))
        calibration = {}
        with self._conn() as c:
            learning_exclusions = c.execute(
                "SELECT start_ts,end_ts FROM learning_exclusions "
                "WHERE device_sn=? AND status='excluded' AND start_ts<? AND end_ts>?",
                (device_sn, upper_bound, since - bucket_s),
            ).fetchall()
            rows = c.execute(
                f"""SELECT (bucket / ?) * ? AS b,
                           SUM(input_wh) AS in_wh,
                           SUM(output_wh) AS out_wh,
                           SUM(solar_wh) AS sol_wh,
                           SUM(ac_input_wh) AS ac_wh,
                           SUM(solar_charge_diverted_wh) AS div_wh,
                           AVG(last_input_w) AS in_w,
                           AVG(last_output_w) AS out_w,
                           AVG(last_solar_w) AS sol_w,
                           AVG(last_ac_input_w) AS ac_w,
                           AVG(last_battery_pct) AS bat,
                           MIN(last_soc_source_ts) AS soc_source_min,
                           MAX(last_soc_source_ts) AS soc_source_max,
                           COUNT(last_soc_source_ts) AS soc_source_known,
                           COUNT(*) AS minute_count,
                           SUM(CASE WHEN last_ac_input_w > 50 THEN 1 ELSE 0 END) AS ac_minutes,
                           SUM({self._grid_sql(device_sn)}) AS grid_wh,
                           AVG({self._grid_sql(device_sn, "w")}) AS grid_w
                    FROM samples
                    WHERE device_sn = ? AND bucket >= ? AND bucket < ?
                    GROUP BY b
                    ORDER BY b""",
                (bucket_s, bucket_s, device_sn, since, upper_bound),
            ).fetchall()
            # Bulk-fetch pack snapshots covering the bucket range when
            # capacity hints permit a system-SOC computation. The same
            # ±30min window the prediction-accuracy join uses.
            packs_by_ts: dict[int, list[float]] = {}
            ts_sorted: list[int] = []
            if main_capacity_wh and pack_capacity_wh and rows:
                ts_min = rows[0][0] - 1800
                ts_max = as_of if include_calibration else min(rows[-1][0] + 1800, upper_bound)
                pack_rows = c.execute(
                    """SELECT ts, soc_pct, pack_sn, source_ts, source, error_code FROM battery_packs
                        WHERE parent_sn = ?
                          AND ts >= ? AND ts < ?""",
                    (device_sn, ts_min, ts_max),
                ).fetchall()
                for ts, soc, *_metadata in pack_rows:
                    if soc is not None:
                        packs_by_ts.setdefault(int(ts), []).append(float(soc))
                ts_sorted = sorted(packs_by_ts)
                if include_calibration and bucket_s == 3600:
                    from forecast_calibration import build_discharge_intervals

                    sample_rows = c.execute(
                        """SELECT bucket, output_wh, solar_wh, ac_input_wh,
                                  last_battery_pct, last_soc_source_ts, last_soc_source
                             FROM samples WHERE device_sn=? AND bucket>=? AND bucket<?
                             ORDER BY bucket""",
                        (device_sn, rows[0][0] - 300, as_of),
                    ).fetchall()
                    calibration = build_discharge_intervals(
                        sample_rows,
                        [(record[0], record[2], record[1], *record[3:]) for record in pack_rows],
                        main_capacity_wh=main_capacity_wh,
                        pack_capacity_wh=pack_capacity_wh,
                        since_ts=rows[0][0], until_ts=as_of,
                    )
            # Per-bucket fraction of time the solar-charge plug was ON,
            # from the controller's decision log. This is the RELIABLE
            # diversion signal — emeter-independent — used by the
            # forecaster's load-profile fit to net the EV charge out of
            # learned demand (the configured EP10 is a non-emeter plug
            # that records solar_charge_diverted_wh=0 even while the car
            # draws ~car_load_w, which otherwise poisons the profile and
            # drives the forecast to 0% SOC). plug_state_before is
            # snapshotted each evaluate tick (~30s), so on/total
            # approximates the on-fraction within the bucket. Absent
            # (None) when no decision covered the bucket — fit falls back.
            plug_on_rows = c.execute(
                """SELECT (decided_at / ?) * ? AS b,
                          SUM(CASE WHEN plug_state_before = 'on'
                                   THEN 1 ELSE 0 END) AS on_n,
                          COUNT(*) AS tot_n
                   FROM solar_charge_decisions
                   WHERE device_sn = ? AND decided_at >= ? AND decided_at < ?
                   GROUP BY b""",
                (bucket_s, bucket_s, device_sn, since, upper_bound),
            ).fetchall()
            plug_on_frac = {int(b): on_n / tot_n
                            for b, on_n, tot_n in plug_on_rows if tot_n}
        out = []
        for r in rows:
            # solar_charge_diverted_wh is GROSS output that was intentionally
            # routed to a downstream load (EV charger) by the solar-charge
            # controller. Exposed as a separate field so the forecaster's
            # load-profile fit can subtract it (real demand only) while
            # other fits (drain model, charge efficiency) keep using the
            # gross output_wh — they need total load, not net of diversion,
            # for their slope math to work out.
            row = {"ts": r[0], "input_wh": r[1] or 0, "output_wh": r[2] or 0,
                   "solar_wh": r[3] or 0, "ac_input_wh": r[4] or 0,
                   "solar_charge_diverted_wh": r[5] or 0,
                   "input_w": int(r[6] or 0), "output_w": int(r[7] or 0),
                   "solar_w": int(r[8] or 0), "ac_input_w": int(r[9] or 0),
                   "battery_pct": int(r[10]) if r[10] is not None else None,
                   "soc_source_ts_min": r[11], "soc_source_ts_max": r[12],
                   "soc_source_known_buckets": r[13],
                   "grid_wh": r[16] or 0, "grid_w": int(r[17] or 0)}
            row["ac_charge_complete"] = (
                r[14] >= bucket_s / 60 * 0.95 and r[15] == r[14]
                and int(r[0]) + bucket_s <= as_of
            )
            if ts_sorted and row["battery_pct"] is not None:
                row["system_soc"] = _capacity_weighted_soc(
                    float(row["battery_pct"]), int(row["ts"]),
                    packs_by_ts, ts_sorted,
                    main_capacity_wh, pack_capacity_wh,
                )
            if plug_on_frac:
                frac = plug_on_frac.get(int(r[0]))
                if frac is not None:
                    row["solar_charge_plug_on_frac"] = frac
            if include_calibration and bucket_s == 3600:
                row["calibration"] = calibration.get(int(r[0]))
                row["history_complete"] = r[14] >= 55 and int(r[0]) + 3600 <= as_of
            # Keep excluded rows in place so adjacent-point fits cannot bridge
            # the interval. Raw energy/SOC remain visible for reconciliation.
            if any(start < int(r[0]) + bucket_s and end > int(r[0])
                   for start, end in learning_exclusions):
                row["soc_fit_excluded"] = True
                if row.get("calibration") is not None:
                    row["calibration"] = {**row["calibration"], "quality": "learning_excluded"}
            out.append(row)
        return out


def _capacity_weighted_soc(main_soc: float,
                           target: int,
                           packs_by_ts: dict[int, list[float]],
                           ts_sorted: list[int],
                           main_wh: int | None,
                           pack_wh: int | None,
                           window_s: int = 1800) -> float:
    """Capacity-weighted system SOC using the closest pack snapshot to
    `target` (within ±window_s). Falls back to `main_soc` when:
      - capacity hints aren't passed (single-unit device or back-compat call),
      - no pack snapshot exists in the window (single-unit device, or
        gap in pack history),
      - the snapshot has no valid pack readings.
    Stays in [0, 100] regardless of input."""
    if not (main_wh and pack_wh and ts_sorted):
        return main_soc
    i = bisect.bisect_left(ts_sorted, target)
    candidates = []
    if i < len(ts_sorted):
        candidates.append(ts_sorted[i])
    if i > 0:
        candidates.append(ts_sorted[i - 1])
    in_window = [ts for ts in candidates if target - window_s <= ts < target + window_s]
    if not in_window:
        return main_soc
    best_ts = min(in_window, key=lambda ts: abs(ts - target))
    pack_socs = packs_by_ts.get(best_ts) or []
    if not pack_socs:
        return main_soc
    total_wh = main_wh + len(pack_socs) * pack_wh
    if total_wh <= 0:
        return main_soc
    stored = main_soc * main_wh + sum(p * pack_wh for p in pack_socs)
    return max(0.0, min(100.0, stored / total_wh))


def _nullable_float(v: Any) -> float | None:
    """float(v) but pass None / unparseable through as None so SQLite stores
    NULL rather than 0.0. Used by battery_packs ingestion where the cloud
    sometimes omits a field instead of returning 0."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _start_of_day(now_ts: int) -> int:
    """User-local midnight as unix seconds.

    Reads the UTC offset from /data/location.json — set by the weather
    client (Open-Meteo) when location is configured, or by the server
    poll loop from the device's own `uo` telemetry field. Falls back to
    the container's TZ env var (likely UTC on slim images)."""
    try:
        import location as device_location
        offset = device_location.get_tz_offset()
        if offset is not None:
            local_now = now_ts + offset
            local_midnight_local = (local_now // 86400) * 86400
            return int(local_midnight_local - offset)
    except Exception as e:
        log.debug("location-based start_of_day failed: %s", e)
    # Fallback: container's localtime (likely UTC on slim images).
    lt = time.localtime(now_ts)
    midnight = time.mktime(time.struct_time(
        (lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0,
         lt.tm_wday, lt.tm_yday, lt.tm_isdst)))
    return int(midnight)
