"""MANUAL and OFF never touch the switches (main.apply_decision / run_optimizer).

Every HA service call goes through ha_client.call_service (turn_on / turn_off
included), so recording it catches any command the control loop would send.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ha_ems")))
from app import main  # noqa: E402
from app.optimizer import EmsDecision, EmsOptimizer, EvSnapshot  # noqa: E402
from app.settings import EmsSettings  # noqa: E402

BAT_SWITCHES = dict(battery_charge_switch="switch.bat_charge",
                    battery_discharge_switch="switch.bat_discharge",
                    battery_standby_switch="switch.bat_standby")


@pytest.fixture
def services(monkeypatch):
    """Record every HA service call instead of sending it."""
    calls = []

    async def call_service(domain, service, data):
        calls.append((service, data.get("entity_id")))
        return True

    async def get_state(eid):
        return None                       # unknown state unless a test says otherwise

    monkeypatch.setattr(main.ha_client, "call_service", call_service)
    monkeypatch.setattr(main.ha_client, "get_state", get_state)
    return calls


def _car(switch_on=True):
    return EvSnapshot(name="Car", charger_switch="switch.car", soc_pct=40,
                      target_soc=80, connected=True, switch_on=switch_on)


def _idle_decision():
    # What the optimizer returns in MANUAL / OFF (battery idle), plus an EV
    # pause that would switch the running charger off if it were applied.
    return EmsDecision(battery="idle", ev_decisions=[
        {"name": "Car", "charger_switch": "switch.car", "decision": "pause", "reason": ""}])


def _apply(mode, decided_mode=None):
    s = EmsSettings(mode=mode, **BAT_SWITCHES)
    return asyncio.run(main.apply_decision(s, _idle_decision(), [_car()],
                                           decided_mode or mode))


# ── apply_decision ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["manual", "off"])
def test_hands_off_modes_send_no_switch_command(services, mode):
    assert _apply(mode) is False
    assert services == []


@pytest.mark.parametrize("mode", ["auto", "eco", "cheap"])
def test_controlling_modes_apply_the_decision(services, mode):
    # The same "idle" decision outside MANUAL/OFF does switch everything off:
    # this is what used to override manual control every cycle.
    assert _apply(mode) is True
    assert sorted(services) == [("turn_off", "switch.bat_charge"),
                                ("turn_off", "switch.bat_discharge"),
                                ("turn_off", "switch.bat_standby"),
                                ("turn_off", "switch.car")]


def test_switching_to_manual_mid_cycle_drops_the_pending_decision(services):
    # Decision computed in AUTO, user picked MANUAL before it was applied.
    assert _apply("manual", decided_mode="auto") is False
    assert services == []


def test_decision_made_in_manual_is_not_applied_after_switch_to_auto(services):
    assert _apply("auto", decided_mode="manual") is False
    assert services == []


# ── Full control-loop cycle ──────────────────────────────────────────────────

@pytest.fixture
def ha(monkeypatch, services):
    """One run_optimizer() cycle against fake HA states, nothing written to disk.

    The user has switched battery charging and the car charger on by hand.
    """
    states = {
        "sensor.solar": "4000", "sensor.grid": "-2500", "sensor.house": "1500",
        "sensor.bat_soc": "50",
        "switch.bat_charge": "on", "switch.bat_discharge": "off",
        "switch.bat_standby": "off",
        "switch.car": "on", "sensor.car_soc": "40", "binary_sensor.car_plug": "on",
    }
    published = {}

    async def get_state(eid):
        return {"state": states[eid], "attributes": {}} if eid in states else None

    async def set_entity_state(eid, state, attributes=None):
        published[eid] = state
        return True

    class _Sink:
        def __getattr__(self, name):
            return lambda *a, **kw: None

    monkeypatch.setattr(main.ha_client, "get_state", get_state)
    monkeypatch.setattr(main.ha_client, "set_entity_state", set_entity_state)
    monkeypatch.setattr(main, "_energy_logger", _Sink())
    monkeypatch.setattr(main, "_consumption_history", _Sink())
    monkeypatch.setattr(main, "_optimizer", EmsOptimizer())
    monkeypatch.setattr(main, "_schedule", [])
    monkeypatch.setattr(main, "_epex_data", {})
    monkeypatch.setattr(main, "_last_state", {})
    monkeypatch.setattr(main, "_meter_last", {})

    def run(mode):
        monkeypatch.setattr(main, "_settings", EmsSettings(
            mode=mode, solar_power_sensor="sensor.solar", grid_power_sensor="sensor.grid",
            house_power_sensor="sensor.house", battery_soc_sensor="sensor.bat_soc",
            evs=[{"name": "Car", "charger_switch": "switch.car",
                  "soc_sensor": "sensor.car_soc", "plug_sensor": "binary_sensor.car_plug",
                  "target_soc": 80}],
            **BAT_SWITCHES))
        asyncio.run(main.run_optimizer())
        return published

    return run


@pytest.mark.parametrize("mode", ["manual", "off"])
def test_control_loop_leaves_switches_alone_but_publishes_state(ha, services, mode):
    published = ha(mode)
    assert services == []                                   # no switch command at all
    assert published["sensor.ha_ems_mode"] == mode          # sensors still updated
    assert published["sensor.ha_ems_battery_decision"] == "idle"
    assert main._last_state["mode"] == mode
    assert main._last_state["reason"] == published["sensor.ha_ems_reason"]
    if mode == "manual":
        assert "manual" in published["sensor.ha_ems_reason"].lower()
    else:
        assert published["sensor.ha_ems_reason"] == "EMS is off"


def test_control_loop_in_auto_does_send_commands(ha, services):
    # Same house in AUTO: the fakes do capture commands, so the empty lists
    # above really mean "nothing sent".
    ha("auto")
    assert services
    assert all(sw.startswith("switch.") for _, sw in services)


# ── Switches sharing one inverter register (Solis 43135) ─────────────────────

@pytest.fixture
def solis(monkeypatch):
    """Fake inverter: charge = 1, discharge = 2, any turn_off writes 0."""
    values = {"switch.bat_charge": 1, "switch.bat_discharge": 2}
    reg = {"value": 0, "writes": []}

    async def get_state(eid):
        return {"state": "on" if reg["value"] == values[eid] else "off"}

    async def call_service(domain, service, data):
        new = values[data["entity_id"]] if service == "turn_on" else 0
        if new != reg["value"]:
            reg["value"] = new
            reg["writes"].append(new)
        return True

    monkeypatch.setattr(main.ha_client, "get_state", get_state)
    monkeypatch.setattr(main.ha_client, "call_service", call_service)

    def apply(action):
        s = EmsSettings(mode="auto", battery_charge_switch="switch.bat_charge",
                        battery_discharge_switch="switch.bat_discharge")
        asyncio.run(main.apply_decision(s, EmsDecision(battery=action), [], "auto"))
        return reg["value"]

    reg["apply"] = apply
    return reg


@pytest.mark.parametrize("action,value", [("charge", 1), ("discharge", 2)])
def test_forced_mode_survives_repeated_cycles(solis, action, value):
    for _ in range(3):
        assert solis["apply"](action) == value
    assert solis["writes"] == [value]      # written once, never interrupted


def test_forced_mode_transitions_on_shared_register(solis):
    assert solis["apply"]("charge") == 1
    assert solis["apply"]("discharge") == 2
    assert solis["apply"]("charge") == 1
    assert solis["apply"]("idle") == 0


def test_history_entities_only_lists_configured_ones():
    s = EmsSettings(battery_soc_sensor="sensor.soc", solar_power_sensor="",
                    evs=[{"name": "My Car", "soc_sensor": "sensor.car"}])
    ents = main.history_entities(s)
    assert ents["bat_soc"] == "sensor.soc"
    assert ents["ev0_soc"] == "sensor.car"
    assert ents["ev0_decision"] == "sensor.ha_ems_ev_my_car_decision"
    assert "solar" not in ents
