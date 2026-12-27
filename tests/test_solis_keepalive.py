"""Solis RC timeout: forced charge / discharge is rewritten before it expires."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ha_ems")))
from app import main  # noqa: E402
from app.optimizer import EmsDecision  # noqa: E402
from app.settings import EmsSettings  # noqa: E402
from app.solis import KeepAlive  # noqa: E402

CHG, DIS = "switch.solis_rc_force_battery_charge", "switch.solis_rc_force_battery_discharge"


class Inverter:
    """43135 with its timeout, behind solis_modbus' write-skipping cache."""

    def __init__(self, monkeypatch, timeout_s=300, rows=None):
        self.now, self.reg, self.cache, self.written_at = 0.0, 0, 0, 0.0
        self.timeout_s, self.refreshes, self.fail = timeout_s, [], False
        self.rows = rows if rows is not None else [
            [CHG, "Solis RC Force Battery Charge", "on"],
            [DIS, "Solis RC Force Battery Discharge", "off"],
            ["number.solis_rc_timeout", "Solis RC Timeout", str(timeout_s / 60)]]
        monkeypatch.setattr(main.ha_client, "get_state", self.get_state)
        monkeypatch.setattr(main.ha_client, "call_service", self.call_service)
        monkeypatch.setattr(main.ha_client, "render_template", self.render)
        monkeypatch.setattr(main, "_rc_keepalive", KeepAlive(clock=lambda: self.now))

    def _write(self, v):
        self.reg = self.cache = v
        self.written_at = self.now

    async def get_state(self, eid):
        return {"state": "on" if self.cache == {CHG: 1, DIS: 2}.get(eid) else "off"}

    async def render(self, template):
        return json.dumps(self.rows)

    async def call_service(self, domain, service, data):
        if domain == "solis_modbus":
            if self.fail:
                return False
            assert data["address"] == 43135
            self.refreshes.append(self.now)
            self._write(data["value"])
            return True
        v = {CHG: 1, DIS: 2}[data["entity_id"]] if service == "turn_on" else 0
        if v != self.cache:
            self._write(v)
        return True

    def tick(self, action, mode="auto", dt=60):
        self.now += dt
        if self.reg and self.now - self.written_at >= self.timeout_s:
            self.reg = self.cache = 0
        before = self.reg
        s = EmsSettings(mode=mode, battery_charge_switch=CHG, battery_discharge_switch=DIS)
        asyncio.run(main.apply_decision(s, EmsDecision(battery=action), [], mode))
        return before


@pytest.mark.parametrize("action,value", [("charge", 1), ("discharge", 2)])
@pytest.mark.parametrize("timeout_s", [300, 180, 1800])
def test_never_expires_during_an_hour(monkeypatch, action, value, timeout_s):
    inv = Inverter(monkeypatch, timeout_s)
    inv.tick(action)
    assert [inv.tick(action) for _ in range(60)] == [value] * 60
    assert 0 < len(inv.refreshes) <= 60 / (3 if timeout_s >= 300 else 1)


def test_stops_when_no_longer_wanted_or_manual(monkeypatch):
    inv = Inverter(monkeypatch)
    inv.tick("charge")
    for _ in range(10):
        inv.tick("idle")
    assert inv.reg == 0 and inv.refreshes == []
    inv.tick("charge")
    for _ in range(10):
        inv.tick("charge", mode="manual")
    assert inv.refreshes == []


def test_failed_refresh_is_retried_next_cycle(monkeypatch):
    inv = Inverter(monkeypatch)
    for _ in range(3):
        inv.tick("charge")
    inv.fail = True
    inv.tick("charge")
    inv.fail = False
    inv.tick("charge")
    assert inv.refreshes == [300.0] and inv.reg == 1


@pytest.mark.parametrize("rows", [
    [],                                                       # other integration
    [["switch.x", "RC Force Battery Charge", "on"]],
    [[CHG, "RC Force Battery Charge", "on"],                  # two inverters
     [CHG.replace("solis", "solis2"), "RC Force Battery Charge", "off"]],
])
def test_never_writes_when_not_sure(monkeypatch, rows):
    inv = Inverter(monkeypatch, timeout_s=1e9, rows=rows)
    for _ in range(20):
        inv.tick("charge")
    assert inv.refreshes == []
