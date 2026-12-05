"""Smart-charge decision log + automation rule firings.

Mixed into EnergyDB. Owns two tables:
  - smart_charge_decisions: one row per controller tick. Each tick's
    plan + executed flag + narration are persisted so we can compute
    predicted-vs-actual sunrise SOC after the night completes.
  - automation_firings: one row per edge-triggered rule firing.
    Pairs of on/off rows give the ON-time history for each Kasa plug.

This is a mixin, not a standalone class — it relies on the host
(EnergyDB) providing `_conn()` and `_packs_in_target_range()`.
Splitting it out shrinks energy_db.py without changing the API.
"""

from __future__ import annotations

import json
import logging
import time

log = logging.getLogger("automation_tables")


class AutomationTablesMixin:
    """Smart-charge + automation-firing storage methods for EnergyDB."""

    # ---------- smart-charge decisions ----------
    def record_smart_charge_decision(self, device_sn: str, plan: dict,
                                     executed: bool,
                                     narration: str = "", *,
                                     input_snapshot: dict | None = None) -> None:
        """Persist one tick's worth of smart-charge decision. Idempotent on
        (decided_at, device_sn) — safe if the periodic tick fires twice
        in the same second — except that an executed active ON/OFF is never
        replaced by a row of another kind (that row takes the next second)."""
        if not device_sn or not plan:
            return
        snapshot_json = None
        if input_snapshot is not None:
            try:
                snapshot_json = json.dumps(input_snapshot, separators=(",", ":"), allow_nan=False)
                if len(snapshot_json.encode()) > 128 * 1024:
                    raise ValueError("snapshot exceeds 128 KiB")
            except (TypeError, ValueError):
                # Diagnostic failure must not erase an otherwise valid
                # decision, including its physical-action audit flag.
                snapshot_json = None
                log.warning("smart-charge input snapshot invalid or oversized; decision retained")
        row = (
            int(plan.get("decided_at") or time.time()),
            device_sn,
            str(plan.get("mode") or "off")[:16],
            str(plan.get("action") or "skip")[:16],
            1 if executed else 0,
            (plan.get("reason") or "")[:256],
            plan.get("current_soc_pct"),
            plan.get("predicted_sunrise_soc_pct"),
            plan.get("target_sunrise_soc_pct"),
            plan.get("deficit_kwh"),
            plan.get("window_start"),
            plan.get("window_end"),
            plan.get("sunrise_ts"),
            plan.get("cheapest_rate"),
            (narration or "")[:512],
            plan.get("baseline_predicted_sunrise_soc_pct"),
            snapshot_json,
        )
        with self._conn() as c:
            # An executed active ON/OFF is the record of what the grid plug
            # was told (the hour's pause, the duration budget and the charge
            # check read it): a later row of another kind in the same second
            # (the tick a settings change wakes right after its OFF) goes to
            # the next free second instead of replacing it.
            decided_at = row[0]
            while True:
                held = c.execute(
                    "SELECT mode, action, executed FROM smart_charge_decisions "
                    "WHERE decided_at=? AND device_sn=?", (decided_at, device_sn)).fetchone()
                if not (held and held[2] and held[0] == "active" and held[1] in ("on", "off")
                        and (held[0], held[1], held[2]) != row[2:5]):
                    break
                decided_at += 1
            row = (decided_at, *row[1:])
            c.execute(
                """INSERT OR REPLACE INTO smart_charge_decisions
                       (decided_at, device_sn, mode, action, executed, reason,
                        current_soc_pct, predicted_sunrise_soc_pct,
                        target_sunrise_soc_pct, deficit_kwh,
                        window_start, window_end, sunrise_ts, cheapest_rate,
                        narration, baseline_predicted_sunrise_soc_pct, input_snapshot_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                row,
            )
            # Bound diagnostic growth without discarding decision history.
            # The partial index keeps this scan off old NULL snapshots.
            now = time.time()
            prune = now - getattr(self, "_last_smart_input_prune", 0) >= 86400
            if prune:
                c.execute("UPDATE smart_charge_decisions SET input_snapshot_json=NULL "
                          "WHERE decided_at < ? AND input_snapshot_json IS NOT NULL",
                          (int(now) - 30 * 86400,))
        if prune:
            self._last_smart_input_prune = now

    def smart_charge_decision_inputs(self, device_sn: str, decided_at: int) -> dict | None:
        """Exact inputs for one device/tick; legacy or expired snapshots are unknown."""
        with self._conn() as c:
            row = c.execute("SELECT input_snapshot_json FROM smart_charge_decisions "
                            "WHERE device_sn=? AND decided_at=?",
                            (device_sn, int(decided_at))).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def smart_charge_decision(self, device_sn: str, decided_at: int) -> dict | None:
        """Retrieve a device-scoped historical tick without a latest-N cutoff."""
        with self._conn() as c:
            row = c.execute("SELECT * FROM smart_charge_decisions WHERE device_sn=? AND decided_at=?",
                            (device_sn, int(decided_at))).fetchone()
        if row is None:
            return None
        result = dict(row)
        result.pop("input_snapshot_json", None)
        result["executed"] = bool(result["executed"])
        return result

    def list_smart_charge_decisions(self, device_sn: str | None = None,
                                    limit: int = 100,
                                    since_ts: int = 0) -> list[dict]:
        """Most-recent-first decision log. since_ts=0 returns everything."""
        params: list = []
        sql = """SELECT decided_at, device_sn, mode, action, executed, reason,
                        current_soc_pct, predicted_sunrise_soc_pct,
                        target_sunrise_soc_pct, deficit_kwh,
                        window_start, window_end, sunrise_ts, cheapest_rate,
                        narration, baseline_predicted_sunrise_soc_pct,
                        -- What the plug itself answered, for the rare row whose
                        -- command it did not confirm (the saved inputs are only
                        -- parsed for those rows).
                        CASE WHEN executed = 0 AND action IN ('on', 'off') AND json_valid(input_snapshot_json)
                             THEN json_extract(input_snapshot_json, '$.actuation.reported_is_on') END
                 FROM smart_charge_decisions"""
        clauses = []
        if device_sn:
            clauses.append("device_sn = ?")
            params.append(device_sn)
        if since_ts:
            clauses.append("decided_at >= ?")
            params.append(int(since_ts))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY decided_at DESC LIMIT ?"
        params.append(int(limit))
        with self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        return [
            {"decided_at": r[0], "device_sn": r[1], "mode": r[2],
             "action": r[3], "executed": bool(r[4]), "reason": r[5],
             "current_soc_pct": r[6], "predicted_sunrise_soc_pct": r[7],
             "target_sunrise_soc_pct": r[8], "deficit_kwh": r[9],
             "window_start": r[10], "window_end": r[11],
             "sunrise_ts": r[12], "cheapest_rate": r[13],
             "narration": r[14],
             "baseline_predicted_sunrise_soc_pct": r[15],
             "reported_is_on": None if r[16] is None else bool(r[16])}
            for r in rows
        ]

    # ---------- solar-charge decisions ----------
    # Mirror of the smart-charge methods for the inverse controller.
    # Kept separate (rather than a flag column on the same table) so
    # query patterns stay simple and the two histories can be paged
    # independently in the UI.
    def record_solar_charge_decision(self, device_sn: str, plan: dict,
                                     executed: bool) -> None:
        """Persist one tick's worth of solar-charge decision. Idempotent
        on (decided_at, device_sn)."""
        if not device_sn or not plan:
            return
        row = (
            int(plan.get("decided_at") or time.time()),
            device_sn,
            str(plan.get("mode") or "off")[:16],
            str(plan.get("action") or "skip")[:16],
            1 if executed else 0,
            (plan.get("reason") or "")[:256],
            plan.get("current_soc_pct"),
            plan.get("predicted_sunrise_soc_pct"),
            plan.get("baseline_predicted_sunrise_soc_pct"),
            plan.get("target_sunrise_soc_pct"),
            plan.get("solar_w"),
            plan.get("load_w"),
            plan.get("surplus_w"),
            plan.get("car_load_w"),
            (plan.get("plug_state_before") or "")[:8],
        )
        with self._conn() as c:
            c.execute(
                """INSERT OR REPLACE INTO solar_charge_decisions
                       (decided_at, device_sn, mode, action, executed, reason,
                        current_soc_pct, predicted_sunrise_soc_pct,
                        baseline_predicted_sunrise_soc_pct,
                        target_sunrise_soc_pct,
                        solar_w, load_w, surplus_w, car_load_w,
                        plug_state_before)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                row,
            )

    def list_solar_charge_decisions(self, device_sn: str | None = None,
                                    limit: int = 100,
                                    since_ts: int = 0) -> list[dict]:
        """Most-recent-first solar-charge decision log."""
        params: list = []
        sql = """SELECT decided_at, device_sn, mode, action, executed, reason,
                        current_soc_pct, predicted_sunrise_soc_pct,
                        baseline_predicted_sunrise_soc_pct,
                        target_sunrise_soc_pct,
                        solar_w, load_w, surplus_w, car_load_w,
                        plug_state_before
                 FROM solar_charge_decisions"""
        clauses = []
        if device_sn:
            clauses.append("device_sn = ?")
            params.append(device_sn)
        if since_ts:
            clauses.append("decided_at >= ?")
            params.append(int(since_ts))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY decided_at DESC LIMIT ?"
        params.append(int(limit))
        with self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        return [
            {"decided_at": r[0], "device_sn": r[1], "mode": r[2],
             "action": r[3], "executed": bool(r[4]), "reason": r[5],
             "current_soc_pct": r[6], "predicted_sunrise_soc_pct": r[7],
             "baseline_predicted_sunrise_soc_pct": r[8],
             "target_sunrise_soc_pct": r[9],
             "solar_w": r[10], "load_w": r[11], "surplus_w": r[12],
             "car_load_w": r[13], "plug_state_before": r[14]}
            for r in rows
        ]

    def solar_charge_diverted_wh_today(self, device_sn: str,
                                       start_of_day_ts: int) -> float:
        """Sum solar_charge_diverted_wh from the samples table for the
        current local day. Used by the dashboard to show today's diverted
        energy alongside today's solar production."""
        if not device_sn:
            return 0.0
        with self._conn() as c:
            r = c.execute(
                "SELECT COALESCE(SUM(solar_charge_diverted_wh), 0) "
                "FROM samples WHERE device_sn = ? AND bucket >= ?",
                (device_sn, int(start_of_day_ts)),
            ).fetchone()
        return float(r[0] if r else 0.0)

    def control_history(self, device_sn: str, start_ts: int, end_ts: int,
                        limit: int = 500) -> dict:
        """Device-scoped control evidence, bounded before each stream's row cap."""
        streams = (
            ("smart_charge", "smart_charge_decisions", "device_sn", "decided_at",
             "decided_at, mode, action, executed, reason, current_soc_pct, "
             "predicted_sunrise_soc_pct, target_sunrise_soc_pct, sunrise_ts"),
            ("solar_charge", "solar_charge_decisions", "device_sn", "decided_at",
             "decided_at, mode, action, executed, reason, current_soc_pct, "
             "solar_w, load_w, surplus_w, plug_state_before"),
            ("automation_firings", "automation_firings", "jackery_sn", "fired_at",
             "id, fired_at, rule_id, rule_name, action, kasa_host, jackery_sn, "
             "soc_at_fire, trigger, operator, threshold"),
        )
        result = {}
        with self._conn() as connection:
            for key, table, device_column, time_column, columns in streams:
                where = f"{device_column}=? AND {time_column}>=? AND {time_column}<?"
                params = (device_sn, int(start_ts), int(end_ts))
                count = connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {where}", params,
                ).fetchone()[0]
                order = f"{time_column}, id" if key == "automation_firings" else time_column
                rows = [dict(row) for row in connection.execute(
                    f"SELECT {columns} FROM {table} WHERE {where} ORDER BY {order} LIMIT ?",
                    (*params, max(1, int(limit))),
                )]
                for row in rows:
                    if "executed" in row:
                        row["executed"] = bool(row["executed"])
                result[key] = {"rows": rows, "row_count": count,
                               "returned_rows": len(rows), "truncated": count > len(rows)}
        return result

    def smart_charge_analytics(self, device_sn: str,
                               days: int = 14,
                               main_capacity_wh: int | None = None,
                               pack_capacity_wh: int | None = None,
                               ) -> list[dict]:
        """For each `decided_at` row whose `sunrise_ts` is in the past,
        return predicted-vs-actual SOC pairs. Used by the Automation tab.

        `actual_sunrise_soc_pct` is capacity-weighted system SOC when
        capacity hints are passed (matching the predicted, which is
        seeded with system SOC); main-only otherwise."""
        # Late import to avoid a circular dep with the host module.
        from energy_db import _capacity_weighted_soc
        cutoff = int(time.time()) - days * 86400
        now = int(time.time())
        with self._conn() as c:
            rows = c.execute(
                """SELECT d.decided_at, d.action, d.executed,
                          d.predicted_sunrise_soc_pct, d.target_sunrise_soc_pct,
                          d.sunrise_ts, d.mode, d.reason,
                          (SELECT AVG(s.last_battery_pct)
                             FROM samples s
                            WHERE s.device_sn = d.device_sn
                              AND s.bucket >= d.sunrise_ts - 1800
                              AND s.bucket <  d.sunrise_ts + 1800
                              AND s.last_battery_pct IS NOT NULL) AS main_soc,
                          d.baseline_predicted_sunrise_soc_pct
                     FROM smart_charge_decisions d
                    WHERE d.device_sn = ?
                      AND d.decided_at >= ?
                      AND d.sunrise_ts IS NOT NULL
                      AND d.sunrise_ts <= ?
                    ORDER BY d.decided_at DESC""",
                (device_sn, cutoff, now),
            ).fetchall()
            # Reuse the same bulk-pack helper as prediction_accuracy:
            # masquerade rows as (made_at, target, predicted, main_soc).
            shaped = [(r[0], r[5], r[3], r[8]) for r in rows]
            packs_by_ts, ts_sorted = self._packs_in_target_range(
                c, device_sn, shaped, main_capacity_wh, pack_capacity_wh,
            )
        out: list[dict] = []
        for r in rows:
            main_soc = r[8]
            if main_soc is None:
                continue
            actual = _capacity_weighted_soc(
                float(main_soc), int(r[5]),
                packs_by_ts, ts_sorted,
                main_capacity_wh, pack_capacity_wh,
            )
            out.append({
                "decided_at": r[0], "action": r[1], "executed": bool(r[2]),
                "predicted_sunrise_soc_pct": r[3],
                "target_sunrise_soc_pct": r[4],
                "sunrise_ts": r[5],
                "mode": r[6],
                "reason": r[7],
                "actual_sunrise_soc_pct": actual,
                "prediction_error_pp": round(actual - float(r[3]), 1)
                                        if r[3] is not None else None,
                "target_hit": (actual >= float(r[4]))
                              if r[4] is not None else None,
                "baseline_predicted_sunrise_soc_pct": r[9],
            })
        return out

    # ---------- automation rule firings ----------
    def record_automation_fire(self, *, rule_id: str, rule_name: str | None,
                               action: str, kasa_host: str,
                               jackery_sn: str | None,
                               soc_at_fire: float | None,
                               trigger: str | None = "soc",
                               operator: str | None = None,
                               threshold: float | None = None,
                               fired_at: int | None = None) -> int | None:
        """Append one row to automation_firings. Called from the rule
        engine on every successful edge-triggered firing. Returns the
        row id, or None if invalid input."""
        if not rule_id or not action or not kasa_host:
            return None
        ts = int(fired_at if fired_at is not None else time.time())
        with self._conn() as c:
            cur = c.execute(
                """INSERT INTO automation_firings
                       (fired_at, rule_id, rule_name, action, kasa_host,
                        jackery_sn, soc_at_fire, trigger, operator, threshold)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ts, rule_id, rule_name, action, kasa_host, jackery_sn,
                 soc_at_fire, trigger, operator, threshold),
            )
            return cur.lastrowid

    def list_automation_firings(self, *,
                                rule_id: str | None = None,
                                kasa_host: str | None = None,
                                days: int = 30,
                                limit: int = 500) -> list[dict]:
        """Return firings, newest first. Filter by rule_id (history per
        rule) or kasa_host (firings on a specific plug, used for duration
        pairing across rules that share a target)."""
        cutoff = int(time.time()) - days * 86400
        clauses = ["fired_at >= ?"]
        params: list = [cutoff]
        if rule_id:
            clauses.append("rule_id = ?")
            params.append(rule_id)
        if kasa_host:
            clauses.append("kasa_host = ?")
            params.append(kasa_host)
        where = " AND ".join(clauses)
        params.append(int(limit))
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT id, fired_at, rule_id, rule_name, action,
                          kasa_host, jackery_sn, soc_at_fire, trigger,
                          operator, threshold
                     FROM automation_firings
                    WHERE {where}
                    ORDER BY fired_at DESC
                    LIMIT ?""",
                params,
            ).fetchall()
        return [
            {"id": r[0], "fired_at": r[1], "rule_id": r[2],
             "rule_name": r[3], "action": r[4], "kasa_host": r[5],
             "jackery_sn": r[6], "soc_at_fire": r[7],
             "trigger": r[8], "operator": r[9], "threshold": r[10]}
            for r in rows
        ]

    def automation_on_intervals(self, kasa_host: str, *,
                                days: int = 30) -> list[dict]:
        """Pair consecutive firings on a Kasa plug into ON intervals.
        Walks firings chronologically: each `on` opens an interval,
        each `off` closes it. Returns the list of intervals plus a
        running total of ON-time. An open interval (last action was
        `on`, no closing `off` yet) is closed at `now` so the user
        can see "currently ON for Xh."

        Robust to:
          - Repeated `on` firings without a closing `off` (consolidates
            to a single interval starting at the first one).
          - Repeated `off` firings without a preceding `on` (drops them
            silently — nothing was on to close).
          - The first event in the window being `off` (drops it; we
            don't know how long it had been on before our window).
        """
        if not kasa_host:
            return []
        firings = list(reversed(
            self.list_automation_firings(
                kasa_host=kasa_host, days=days, limit=10000,
            )
        ))  # oldest first for state-machine pairing
        intervals: list[dict] = []
        open_at: int | None = None
        open_rule: dict | None = None
        for f in firings:
            if f["action"] == "on" and open_at is None:
                open_at = f["fired_at"]
                open_rule = f
            elif f["action"] == "off" and open_at is not None:
                intervals.append({
                    "on_at": open_at,
                    "off_at": f["fired_at"],
                    "duration_s": f["fired_at"] - open_at,
                    "opened_by_rule_id": open_rule["rule_id"] if open_rule else None,
                    "opened_by_rule_name": open_rule["rule_name"] if open_rule else None,
                    "closed_by_rule_id": f["rule_id"],
                    "closed_by_rule_name": f["rule_name"],
                    "open": False,
                })
                open_at = None
                open_rule = None
            # repeated on/off without a complement → ignore (state stays as-is)
        if open_at is not None:
            now = int(time.time())
            intervals.append({
                "on_at": open_at,
                "off_at": None,
                "duration_s": now - open_at,
                "opened_by_rule_id": open_rule["rule_id"] if open_rule else None,
                "opened_by_rule_name": open_rule["rule_name"] if open_rule else None,
                "closed_by_rule_id": None,
                "closed_by_rule_name": None,
                "open": True,
            })
        return intervals
