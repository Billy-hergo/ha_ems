"""Battery limits that follow HA entities (main.refresh_battery_limits)."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ha_ems")))
from app import main  # noqa: E402


@pytest.fixture
def ha(monkeypatch):
    states = {}

    async def get_state(eid):
        return states.get(eid)

    monkeypatch.setattr(main.ha_client, "get_state", get_state)
    s = main._settings
    for k, v in dict(battery_max_charge_w=3000, battery_max_discharge_w=3000,
                     battery_min_soc=10, battery_max_soc=95, battery_nominal_voltage=51.2,
                     battery_max_charge_entity="", battery_max_discharge_entity="",
                     battery_min_soc_entity="", battery_max_soc_entity="").items():
        monkeypatch.setattr(s, k, v)
    return states, s


def _st(value, unit):
    return {"state": str(value), "attributes": {"unit_of_measurement": unit}}


def test_fixed_values_without_entities(ha):
    lim = asyncio.run(main.refresh_battery_limits())
    assert (lim["max_charge_w"], lim["min_soc"], lim["max_soc"]) == (3000, 10, 95)
    assert lim["max_charge_w_source"] == "fixed"


def test_entities_in_kw_amps_and_percent(ha):
    states, s = ha
    states.update({
        "number.inv_charge": _st(4.5, "kW"),
        "number.inv_discharge": _st(50, "A"),
        "number.inv_min_soc": _st(20, "%"),
        "number.inv_max_soc": _st(90, "%"),
    })
    s.battery_max_charge_entity = "number.inv_charge"
    s.battery_max_discharge_entity = "number.inv_discharge"
    s.battery_min_soc_entity = "number.inv_min_soc"
    s.battery_max_soc_entity = "number.inv_max_soc"
    lim = asyncio.run(main.refresh_battery_limits())
    assert lim["max_charge_w"] == 4500
    assert lim["max_discharge_w"] == 2560          # 50 A × 51.2 V
    assert (lim["min_soc"], lim["max_soc"]) == (20, 90)
    assert lim["min_soc_source"] == "number.inv_min_soc"


def test_unavailable_entity_falls_back_to_fixed(ha):
    states, s = ha
    states["sensor.max_charge"] = {"state": "unavailable", "attributes": {}}
    s.battery_max_charge_entity = "sensor.max_charge"
    lim = asyncio.run(main.refresh_battery_limits())
    assert lim["max_charge_w"] == 3000 and lim["max_charge_w_source"] == "fixed"


def test_inconsistent_soc_range_falls_back(ha):
    states, s = ha
    states["number.min"] = _st(96, "%")
    s.battery_min_soc_entity = "number.min"        # min 96 > max 95
    lim = asyncio.run(main.refresh_battery_limits())
    assert (lim["min_soc"], lim["max_soc"]) == (10, 95)


def test_limit_change_detection():
    a = {"max_charge_w": 3000, "max_discharge_w": 3000, "min_soc": 10, "max_soc": 95}
    assert not main._limits_changed(a, dict(a, max_charge_w=3020))
    assert main._limits_changed(a, dict(a, min_soc=20))
