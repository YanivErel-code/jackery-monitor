"""The emergency charge in the server: which plug it turns on, that the planner
does not end it early, and that it works while the bridge is silent."""
from __future__ import annotations

import pytest
from test_full_charge_server import NOW, advance, monitor


@pytest.fixture()
def low(monitor):
    configure(monitor)
    main_at(monitor, 4)
    return monitor


def configure(mod, **changes):
    """set_config replaces the whole setup, so it is given whole."""
    mod.smart_charge.set_config({"mode": "active", "kasa_device_host": "test-plug", "target_sunrise_soc_pct": 32,
                                 "max_on_duration_minutes": 60, "full_charge_enabled": False, **changes},
                                device_sn="MAIN")


def main_at(mod, pct):
    now = mod.time.time()
    mod.state.last_status["battery_percent"] = pct
    mod.state.last_cloud_meta = {
        "devices": [{"device_sn": "MAIN", "model_code": 13, "api_family": "portable"}],
        "devices_telemetry": {"MAIN": {"ts": now, "telemetry": {
            "battery_percent": pct, "soc_source_ts": now - 1, "soc_source": "mqtt"}}}}


async def tick(mod):
    await mod._rescue_tick(mod.state.last_cloud_meta["devices_telemetry"])


def commands(mod):
    return [call.args for call in mod.toggle.await_args_list]


async def test_it_turns_on_the_plug_of_smart_charge_once(low):
    await tick(low)
    await tick(low)
    assert commands(low) == [("test-plug", True)]
    with low.state.energy._conn() as c:
        rows = c.execute("SELECT rule_id, kasa_host, soc_at_fire FROM automation_firings").fetchall()
    assert [tuple(row) for row in rows] == [("rescue-watchdog", "test-plug", 4.0)]


@pytest.mark.parametrize("mode", ["test", "off"])
async def test_outside_active_mode_that_plug_is_left_alone(low, mode):
    configure(low, mode=mode)
    await tick(low)
    assert commands(low) == []


async def test_the_plug_of_an_enabled_rule_comes_first(low, monkeypatch):
    rules = [{"action": "on", "enabled": False, "kasa_host": "old-plug"},
             {"action": "on", "enabled": True, "kasa_host": "rule-plug", "jackery_device_sn": "MAIN"}]
    monkeypatch.setattr(low.state.automation, "list_rules", lambda: rules)
    assert low._rescue_host_for("MAIN") == "rule-plug"
    rules.pop()
    assert low._rescue_host_for("MAIN") == "test-plug"


async def test_the_planner_keeps_it_on_until_the_main_unit_has_recovered(low, monkeypatch):
    await tick(low)
    for minutes, pct in ((5, 5), (60, 12), (120, 19)):
        advance(low, monkeypatch, NOW + minutes * 60)
        main_at(low, pct)
        await tick(low)
        plan = await low._smart_charge_evaluate(device_sn="MAIN")
        assert plan.action == "on", pct
        assert plan.reason == f"emergency charge: the main unit is at {pct}%; charging until it is back at 20%"
        # A spent duration budget must not make the next look come at once, over and over.
        assert low.smart_charge.next_check_delay([plan], now=NOW + minutes * 60) > 60
    advance(low, monkeypatch, NOW + 180 * 60)
    main_at(low, 20)
    await tick(low)
    plan = await low._smart_charge_evaluate(device_sn="MAIN")
    assert (plan.action, plan.reason.split(";")[0]) == ("off", "AC not needed")
    assert [on for _, on in commands(low)] == [True, True, True, True, False]


async def test_without_an_emergency_the_planner_decides_alone(low):
    main_at(low, 12)
    await tick(low)
    assert (await low._smart_charge_evaluate(device_sn="MAIN")).action == "off"


async def test_laundry_comes_first(low, monkeypatch):
    await tick(low)
    monkeypatch.setattr(low.lg_thinq, "block_reason", lambda cfg, **kw: "LG 240 V interlock: Dryer is ON")
    plan = await low._smart_charge_evaluate(device_sn="MAIN")
    assert (plan.action, plan.reason) == ("off", "LG 240 V interlock: Dryer is ON")


async def test_a_refused_switch_is_tried_again(low):
    low.toggle.side_effect = [low.lg_thinq.InterlockBlocked("Dryer is ON"), None]
    await tick(low)
    assert low.state.rescue_by_sn["MAIN"].fired is False
    await tick(low)
    assert low.state.rescue_by_sn["MAIN"].fired is True


async def test_it_still_works_when_the_bridge_says_nothing_more(low, monkeypatch):
    """The last reading was 4%, the plug did not answer then, and now the bridge is silent."""
    low.toggle.side_effect = OSError("no answer")
    await tick(low)
    low.toggle.side_effect = None
    low.toggle.reset_mock()

    class Over(Exception):
        pass

    async def nothing():
        return None

    async def sleep(_):
        raise Over
    monkeypatch.setattr(low.time, "time", lambda: NOW + 600)
    monkeypatch.setattr(low.state.client, "poll", nothing)
    monkeypatch.setattr(low.asyncio, "sleep", sleep)
    with pytest.raises(Over):
        await low.poll_loop()
    assert commands(low) == [("test-plug", True)]
    assert low.state.rescue_by_sn["MAIN"].last_fire_reason == "deadman"


async def test_having_no_plug_is_said_once_in_ten_minutes(low, monkeypatch, caplog):
    configure(low, kasa_device_host=None)
    for second in range(0, 1200, 2):
        advance(low, monkeypatch, NOW + second)
        main_at(low, 4)
        await tick(low)
    assert caplog.text.count("names a grid plug") == 2
