"""The weather the solar forecast works from: the hour-by-hour mean of two
models where both have the hour, the first model alone elsewhere.

Replayed over 2026-05-12..12-20 as the forecasts were issued, the mean of
ECMWF IFS 0.25 and NBM missed the rest of the day's solar by 6.1% at 08:00
against 6.6% for ECMWF alone (7.4 -> 6.6% at noon); the day-ahead total was
unchanged."""
from __future__ import annotations

import sqlite3
import time
from typing import ClassVar

import httpx
import pytest

import weather_client

IFS, NBM = "ecmwf_ifs025", "ncep_nbm_conus"


@pytest.fixture(autouse=True)
def _clear_cache():
    weather_client._cache.clear()
    yield
    weather_client._cache.clear()


class _Client:
    """Answers each request from a function of its params and records them.
    The answer is a payload, an exception to raise, or (status, payload)."""
    def __init__(self, answer, calls):
        self._answer, self._calls = answer, calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, params=None):
        self._calls.append(dict(params or {}))
        result = self._answer(params or {})
        if isinstance(result, Exception):
            raise result
        status, payload = result if isinstance(result, tuple) else (200, result)
        return httpx.Response(status, json=payload, request=httpx.Request("GET", url))


class _Stored:
    """Captures what the fetch persists instead of writing a database."""
    observations: ClassVar[list[dict]] = []
    forecast: ClassVar[list[dict]] = []

    def __init__(self, *a, **k):
        pass

    def upsert_weather_observations(self, rows):
        _Stored.observations = list(rows)
        return len(rows)

    def replace_weather_forecast(self, rows, fetched_at):
        _Stored.forecast = list(rows)
        return len(rows)


def _setup(monkeypatch, answer, models=f"{IFS},{NBM}"):
    calls = []
    monkeypatch.setattr(weather_client.httpx, "AsyncClient", lambda *a, **k: _Client(answer, calls))
    monkeypatch.setattr(weather_client, "WEATHER_MODEL", models)
    import energy_db
    monkeypatch.setattr(energy_db, "EnergyDB", _Stored)
    _Stored.observations, _Stored.forecast = [], []
    return calls


def _payload(times, ghi, direct, diffuse, cloud):
    return {"hourly": {"time": times, "shortwave_radiation": ghi, "direct_radiation": direct,
                       "diffuse_radiation": diffuse, "cloud_cover": cloud},
            "utc_offset_seconds": 0, "timezone": "GMT"}


def _hours(n, start=None):
    start = int(time.time()) // 3600 * 3600 - 2 * 3600 if start is None else start
    return [start + 3600 * i for i in range(n)]


def _ifs(times):
    return _payload(times, [400.0, 500.0, 600.0, 700.0], [300.0, 400.0, 500.0, 600.0],
                    [100.0, 100.0, 100.0, 100.0], [20.0, 40.0, 60.0, 80.0])


def _nbm(times):
    # NBM's radiation stops about 36 h into each run; cloud cover goes on.
    return _payload(times, [200.0, 300.0, None, None], [100.0, 150.0, None, None],
                    [100.0, 150.0, None, None], [0.0, 20.0, 30.0, 40.0])


def _rows(out):
    return [(r["ghi_w_m2"], r.get("direct_w_m2"), r.get("diffuse_w_m2"), r["cloud_cover_pct"])
            for r in out["hourly"]]


@pytest.mark.asyncio
async def test_blend_is_the_mean_where_both_models_have_the_hour(monkeypatch):
    times = _hours(4)
    calls = _setup(monkeypatch, lambda p: _ifs(times) if p.get("models") == IFS else _nbm(times))
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert [c.get("models") for c in calls] == [IFS, NBM]
    assert out["model"] == f"{IFS}+{NBM}"
    assert _rows(out) == [(300.0, 200.0, 100.0, 10.0), (400.0, 275.0, 125.0, 30.0),
                          (600.0, 500.0, 100.0, 60.0), (700.0, 600.0, 100.0, 80.0)]
    for ghi, direct, diffuse, _ in _rows(out):
        assert direct + diffuse == pytest.approx(ghi)     # the split stays whole


@pytest.mark.asyncio
async def test_each_stored_hour_records_its_source(monkeypatch):
    # one past hour, then future hours: NBM covers the first two of those
    times = _hours(4, int(time.time()) // 3600 * 3600)
    nbm = _payload(times, [200.0, 300.0, 400.0, None], [100.0, 150.0, 300.0, None],
                   [100.0, 150.0, 100.0, None], [0.0, 20.0, 30.0, 40.0])
    _setup(monkeypatch, lambda p: _ifs(times) if p.get("models") == IFS else nbm)
    await weather_client.fetch_irradiance(37.0, -122.0)
    past = {r["ts"]: r["model"] for r in _Stored.observations}
    future = {r["ts"]: r["model"] for r in _Stored.forecast}
    assert past == {times[0]: f"{IFS}+{NBM}"}
    assert future == {times[1]: f"{IFS}+{NBM}", times[2]: f"{IFS}+{NBM}", times[3]: IFS}


@pytest.mark.asyncio
async def test_with_three_models_each_hour_names_only_the_models_in_it(monkeypatch):
    times = _hours(4)
    third = _payload(times, [100.0, None, None, None], [50.0, None, None, None],
                     [50.0, None, None, None], [0.0, 0.0, 0.0, 0.0])
    _setup(monkeypatch, lambda p: {IFS: _ifs(times), NBM: _nbm(times)}.get(p.get("models"), third),
           models=f"{IFS},{NBM},third")
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert out["model"] == f"{IFS}+{NBM}+third"
    assert [r["ghi_w_m2"] for r in out["hourly"]][:2] == [pytest.approx(700.0 / 3), 400.0]
    stored = {r["ts"]: r["model"] for r in _Stored.observations + _Stored.forecast}
    assert stored == {times[0]: f"{IFS}+{NBM}+third", times[1]: f"{IFS}+{NBM}", times[2]: IFS, times[3]: IFS}


@pytest.mark.asyncio
async def test_hours_are_matched_by_time_not_by_position(monkeypatch):
    times = _hours(4)
    # NBM starts an hour later, lists its hours out of order, repeats one, and has one ECMWF never mentions
    nbm = _payload([times[3] + 3600, times[2], times[1], times[1]], [999.0, 200.0, 300.0, 300.0],
                   [899.0, 100.0, 200.0, 200.0], [100.0, 100.0, 100.0, 100.0], [0.0, 0.0, 0.0, 0.0])
    _setup(monkeypatch, lambda p: _ifs(times) if p.get("models") == IFS else nbm)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert [r["ts"] for r in out["hourly"]] == times               # ECMWF's hours, nothing added
    assert [r["ghi_w_m2"] for r in out["hourly"]] == [400.0, 400.0, 400.0, 700.0]


@pytest.mark.asyncio
async def test_an_ecmwf_hour_without_the_split_is_kept_as_is(monkeypatch):
    times = _hours(2)
    ifs = _payload(times, [400.0, 500.0], [None, 400.0], [None, 100.0], [20.0, 40.0])
    nbm = _payload(times, [200.0, 300.0], [100.0, 150.0], [100.0, 150.0], [0.0, 20.0])
    _setup(monkeypatch, lambda p: ifs if p.get("models") == IFS else nbm)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    first, second = out["hourly"]
    assert first == {"ts": times[0], "ghi_w_m2": 400.0, "cloud_cover_pct": 20.0}
    assert second["ghi_w_m2"] == 400.0 and out["model"] == f"{IFS}+{NBM}"


@pytest.mark.asyncio
@pytest.mark.parametrize("odd", [[], "text", 5, {"hourly": []}])
async def test_an_odd_answer_from_ecmwf_falls_back_to_the_default(monkeypatch, odd):
    times = _hours(2)
    default = _payload(times, [50.0, 60.0], [40.0, 50.0], [10.0, 10.0], [0.0, 0.0])
    calls = _setup(monkeypatch, lambda p: odd if p.get("models") == IFS else (_nbm(times) if p.get("models") else default))
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert [c.get("models") for c in calls] == [IFS, None]
    assert out["model"] == "best_match" and [r["ghi_w_m2"] for r in out["hourly"]] == [50.0, 60.0]


@pytest.mark.asyncio
async def test_an_odd_answer_from_every_model_serves_the_stored_forecast(monkeypatch):
    import location
    now = time.time()
    future = [{"ts": int(now) // 3600 * 3600 + 3600 * (i + 1), "ghi_w_m2": 500.0, "cloud_cover_pct": 5.0}
              for i in range(48)]

    class _LastGood(_Stored):
        def get_weather_forecast(self, since_ts=0):
            return [r for r in future if r["ts"] >= since_ts], int(now) - 600

        def list_weather_observations(self, since_ts=0, limit=0):
            return []
    _setup(monkeypatch, lambda p: [])
    import energy_db
    monkeypatch.setattr(energy_db, "EnergyDB", _LastGood)
    monkeypatch.setattr(location, "get_tz_offset", lambda: 0)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert out.get("stale") is True and not out.get("error") and len(out["hourly"]) == 48


@pytest.mark.asyncio
@pytest.mark.parametrize("nbm", [
    httpx.ConnectTimeout(""),
    (500, {"error": True, "reason": "server"}),
    (400, {"error": True, "reason": "No data is available for this location"}),
    {"error": True, "reason": "odd 200"},
    "all null",
])
async def test_a_failing_second_model_leaves_the_first_alone_not_the_default(monkeypatch, nbm):
    times = _hours(4)
    if nbm == "all null":
        nbm = _payload(times, [None] * 4, [None] * 4, [None] * 4, [None] * 4)
    calls = _setup(monkeypatch, lambda p: _ifs(times) if p.get("models") == IFS else nbm)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert [c.get("models") for c in calls] == [IFS, NBM]   # no call for Open-Meteo's default
    assert out["model"] == IFS
    assert _rows(out) == [(400.0, 300.0, 100.0, 20.0), (500.0, 400.0, 100.0, 40.0),
                          (600.0, 500.0, 100.0, 60.0), (700.0, 600.0, 100.0, 80.0)]
    assert not out.get("stale") and not out.get("error")
    assert {r["model"] for r in _Stored.observations + _Stored.forecast} == {IFS}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [httpx.ConnectTimeout(""), "gap"])
async def test_a_failing_first_model_still_falls_back_to_the_default(monkeypatch, first):
    times = _hours(2)
    default = _payload(times, [50.0, 60.0], [40.0, 50.0], [10.0, 10.0], [0.0, 0.0])
    gappy = _payload(times, [100.0, None], [90.0, None], [10.0, None], [0.0, 0.0])

    def answer(params):
        if params.get("models") == IFS:
            return gappy if first == "gap" else first
        if params.get("models") == NBM:
            return _nbm(times)
        return default
    calls = _setup(monkeypatch, answer)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert [c.get("models") for c in calls] == [IFS, None]  # NBM is never mixed into the default
    assert out["model"] == "best_match"
    assert [r["ghi_w_m2"] for r in out["hourly"]] == [50.0, 60.0]
    assert {r["model"] for r in _Stored.observations + _Stored.forecast} == {"best_match"}


@pytest.mark.asyncio
async def test_an_hour_is_averaged_only_with_the_whole_sunlight_split(monkeypatch):
    times = _hours(2)
    nbm = _payload(times, [200.0, 300.0], [100.0, None], [100.0, 150.0], [0.0, 0.0])
    _setup(monkeypatch, lambda p: _ifs(times[:2] + _hours(2, times[-1] + 3600)) if p.get("models") == IFS else nbm)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    first, second = _rows(out)[:2]
    assert first == (300.0, 200.0, 100.0, 10.0)
    assert second == (500.0, 400.0, 100.0, 40.0)      # NBM lacked direct here: ECMWF's hour as is


@pytest.mark.asyncio
async def test_a_malformed_second_answer_never_drops_the_forecast(monkeypatch):
    times = _hours(4)
    broken = {"hourly": {"time": [None, "x"], "shortwave_radiation": [1, 2], "direct_radiation": [1, 2],
                         "diffuse_radiation": [0, 0]}}
    _setup(monkeypatch, lambda p: _ifs(times) if p.get("models") == IFS else broken)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert out["model"] == IFS and not out.get("stale") and not out.get("error")
    assert [r["ghi_w_m2"] for r in out["hourly"]] == [400.0, 500.0, 600.0, 700.0]


def test_model_list_is_read_at_call_time(monkeypatch):
    monkeypatch.setattr(weather_client, "WEATHER_MODEL", f" {IFS} , {NBM} ,")
    assert weather_client._models() == [IFS, NBM]
    monkeypatch.setattr(weather_client, "WEATHER_MODEL", IFS)
    assert weather_client._models() == [IFS]
    monkeypatch.setattr(weather_client, "WEATHER_MODEL", "")
    assert weather_client._models() == []


def test_the_default_is_ecmwf_with_nbm_averaged_in():
    import os
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "JACKERY_WEATHER_MODEL"}
    out = subprocess.run([sys.executable, "-c", "import weather_client; print(weather_client._models())"],
                         env=env, capture_output=True, text=True, check=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.stdout.strip() == str([IFS, NBM])


@pytest.mark.asyncio
async def test_the_cache_is_kept_per_model_setting(monkeypatch):
    times = _hours(4)
    calls = _setup(monkeypatch, lambda p: _ifs(times) if p.get("models") == IFS else _nbm(times))
    await weather_client.fetch_irradiance(37.0, -122.0)
    monkeypatch.setattr(weather_client, "WEATHER_MODEL", IFS)
    out = await weather_client.fetch_irradiance(37.0, -122.0)
    assert out["model"] == IFS and [c.get("models") for c in calls] == [IFS, NBM, IFS]


def test_database_keeps_each_hours_first_source(tmp_path):
    from energy_db import EnergyDB
    db = EnergyDB(str(tmp_path / "energy.db"))
    db.upsert_weather_observations([{"ts": 3600, "ghi_w_m2": 400.0, "cloud_cover_pct": 10.0, "model": IFS}])
    # a later fetch never rewrites the hour, nor where it came from
    db.upsert_weather_observations([{"ts": 3600, "ghi_w_m2": 300.0, "cloud_cover_pct": 10.0,
                                     "direct_w_m2": 200.0, "diffuse_w_m2": 100.0, "model": f"{IFS}+{NBM}"}])
    (row,) = db.list_weather_observations()
    assert row["ghi_w_m2"] == 400.0 and row["model"] == IFS
    db.upsert_weather_observations([{"ts": 7200, "ghi_w_m2": 100.0, "cloud_cover_pct": 0.0}])
    assert "model" not in db.list_weather_observations()[1]          # unknown stays unknown
    db.replace_weather_forecast([{"ts": 10800, "ghi_w_m2": 500.0, "cloud_cover_pct": 0.0, "model": f"{IFS}+{NBM}"},
                                 {"ts": 14400, "ghi_w_m2": 500.0, "cloud_cover_pct": 0.0}], fetched_at=100)
    rows, _ = db.get_weather_forecast()
    assert rows[0]["model"] == f"{IFS}+{NBM}" and "model" not in rows[1]


def test_an_existing_database_gains_the_source_column(tmp_path):
    path = str(tmp_path / "energy.db")
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE weather_observations (ts INTEGER NOT NULL, ghi_w_m2 REAL NOT NULL, "
                  "cloud_cover_pct REAL, direct_w_m2 REAL, diffuse_w_m2 REAL, PRIMARY KEY (ts))")
        c.execute("CREATE TABLE weather_forecast (ts INTEGER NOT NULL, ghi_w_m2 REAL NOT NULL, "
                  "cloud_cover_pct REAL, direct_w_m2 REAL, diffuse_w_m2 REAL, fetched_at INTEGER NOT NULL, "
                  "PRIMARY KEY (ts))")
        c.execute("INSERT INTO weather_observations VALUES (3600, 400, 10, 300, 100)")
    from energy_db import EnergyDB
    db = EnergyDB(path)
    with sqlite3.connect(path) as c:
        for table in ("weather_observations", "weather_forecast"):
            assert "model" in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
    assert db.list_weather_observations() == [{"ts": 3600, "ghi_w_m2": 400.0, "cloud_cover_pct": 10.0,
                                               "direct_w_m2": 300.0, "diffuse_w_m2": 100.0}]
