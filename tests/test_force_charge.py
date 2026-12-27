"""The "force charge" button: works in every mode and always ends."""
import asyncio
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ha_ems")))
from app import main  # noqa: E402
from app.optimizer import EmsDecision, EmsOptimizer  # noqa: E402
from app.settings import EmsSettings  # noqa: E402
from app.solis import KeepAlive  # noqa: E402

CHG, DIS, CAR = "switch.chg", "switch.dis", "switch.car"


@pytest.fixture
def home(monkeypatch):
    st = {CHG: "off", DIS: "off", CAR: "on", "sensor.soc": "50"}
    calls = []

    async def get_state(eid):
        return {"state": st[eid], "attributes": {}} if eid in st else None

    async def call_service(domain, service, data):
        calls.append((service, data["entity_id"]))
        st[data["entity_id"]] = service[5:]
        return True

    async def ok(*a, **k):
        return True

    async def none(*a, **k):
        return None

    class Sink:
        def __getattr__(self, name):
            return lambda *a, **kw: None

    for name, fn in dict(get_state=get_state, call_service=call_service,
                         set_entity_state=ok, render_template=none).items():
        monkeypatch.setattr(main.ha_client, name, fn)
    monkeypatch.setattr(main.settings_module, "save_runtime", lambda s: None)
    for name, v in dict(_energy_logger=Sink(), _consumption_history=Sink(), _epex_data={},
                        _optimizer=EmsOptimizer(), _schedule=[], _last_state={},
                        _meter_last={}, _rc_keepalive=KeepAlive()).items():
        monkeypatch.setattr(main, name, v)

    def setup(mode, **kw):
        s = EmsSettings(mode=mode, battery_soc_sensor="sensor.soc", battery_max_soc=95,
                        evs=[{"name": "Car", "charger_switch": CAR}],
                        **{"battery_charge_switch": CHG, "battery_discharge_switch": DIS, **kw})
        monkeypatch.setattr(main, "_settings", s)
        return s
    setup.st, setup.calls = st, calls
    return setup


def press(minutes):
    return asyncio.run(main.api_force_charge(main.ForceCharge(minutes=minutes))).status_code


def cycle():
    asyncio.run(main.run_optimizer())


@pytest.mark.parametrize("mode", ["auto", "eco", "cheap", "manual", "off"])
def test_charges_until_stopped_in_every_mode(home, mode):
    home(mode)
    assert press(60) == 200
    cycle()
    assert home.st[CHG] == "on" and main._last_state["battery"] == "charge"
    assert ("turn_off", CHG) not in home.calls
    if mode in ("manual", "off"):
        assert not [c for c in home.calls if c[1] == CAR]
    assert press(0) == 200
    assert home.st[CHG] == "off"


@pytest.mark.parametrize("mode", ["auto", "manual"])
@pytest.mark.parametrize("why", ["expired", "full"])
def test_ends_by_itself(home, mode, why):
    s = home(mode)
    press(60)
    if why == "expired":
        s.force_charge_until = (datetime.now() - timedelta(seconds=1)).isoformat()
    else:
        home.st["sensor.soc"] = "95"
    cycle()
    assert home.st[CHG] == "off" and s.force_charge_until == ""
    home.calls.clear()
    if mode == "manual":
        cycle()
        assert home.calls == []          # hands off again


def test_changing_mode_ends_it(home):
    s = home("auto")
    press(60)
    asyncio.run(main.api_set_mode(main.ModeUpdate(mode="manual")))
    assert home.st[CHG] == "off" and s.force_charge_until == ""


def test_refused_without_switch_when_full_or_bad_duration(home):
    home("auto", battery_charge_switch="")
    assert press(60) == 400
    s = home("auto")
    assert press(-1) == press(9999) == 400
    home.st["sensor.soc"] = "96"
    assert press(60) == 400
    assert s.force_charge_until == "" and home.calls == []


def test_decision_from_before_the_click_is_dropped(home):
    s = home("auto")
    s.force_charge_until = (datetime.now() + timedelta(hours=1)).isoformat()
    assert asyncio.run(main.apply_decision(s, EmsDecision(battery="idle"), [], "auto")) is False
    s.force_charge_until = ""
    assert asyncio.run(main.apply_decision(s, EmsDecision(battery="charge"), [], "auto", True)) is False
    assert home.calls == []
