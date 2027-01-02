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
                        **{"evs": [{"name": "Car", "charger_switch": CAR}],
                           "battery_charge_switch": CHG, "battery_discharge_switch": DIS, **kw})
        monkeypatch.setattr(main, "_settings", s)
        return s
    setup.st, setup.calls = st, calls
    return setup


def press(minutes, action="charge"):
    req = main.ForceRequest(action=action if minutes else "stop", minutes=minutes)
    return asyncio.run(main.api_force(req)).status_code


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
        s.force_until = (datetime.now() - timedelta(seconds=1)).isoformat()
    else:
        home.st["sensor.soc"] = "95"
    cycle()
    assert home.st[CHG] == "off" and s.force_until == ""
    home.calls.clear()
    if mode == "manual":
        cycle()
        assert home.calls == []          # hands off again


def test_changing_mode_ends_it(home):
    s = home("auto")
    press(60)
    asyncio.run(main.api_set_mode(main.ModeUpdate(mode="manual")))
    assert home.st[CHG] == "off" and s.force_until == ""


def test_refused_without_switch_when_full_or_bad_duration(home):
    home("auto", battery_charge_switch="")
    assert press(60) == 400
    s = home("auto")
    assert press(-1) == press(9999) == 400
    home.st["sensor.soc"] = "96"
    assert press(60) == 400
    assert s.force_until == "" and home.calls == []


def test_decision_from_before_the_click_is_dropped(home):
    s = home("auto")
    s.force_action = "charge"
    s.force_until = (datetime.now() + timedelta(hours=1)).isoformat()
    assert asyncio.run(main.apply_decision(s, EmsDecision(battery="idle"), [], "auto")) is False
    s.force_until = ""
    assert asyncio.run(main.apply_decision(s, EmsDecision(battery="charge"), [], "auto", "charge")) is False
    assert home.calls == []


# ── Discharge, and "charge the car now" ──────────────────────────────────────

CAR2 = "switch.car2"
EVS = [{"name": "Other", "charger_switch": CAR},
       {"name": "Car", "charger_switch": CAR2, "soc_sensor": "sensor.car", "target_soc": 80,
        "plug_sensor": "binary_sensor.plug", "power_sensor": "sensor.car_w"}]


def to_car():
    return asyncio.run(main.api_force(main.ForceRequest(action="car", ev=1))).status_code


@pytest.fixture
def car(home):
    home.st.update({CAR2: "off", "sensor.car": "40", "binary_sensor.plug": "on", "sensor.car_w": "5000"})
    return home


@pytest.mark.parametrize("mode", ["auto", "manual", "off"])
def test_force_discharge_stops_at_min_soc(home, mode):
    s = home(mode)
    assert press(60, "discharge") == 200
    assert (home.st[DIS], home.st[CHG]) == ("on", "off")
    home.st["sensor.soc"] = str(s.battery_min_soc)
    cycle()
    assert home.st[DIS] == "off" and s.force_action == ""
    assert press(60, "discharge") == 400


@pytest.mark.parametrize("mode", ["auto", "eco", "cheap", "manual", "off"])
def test_car_charges_now_without_forcing_the_battery(car, mode):
    car(mode, evs=EVS)
    assert to_car() == 200
    cycle()
    assert car.st[CAR2] == "on" and car.st[DIS] == "off"
    assert [(e["name"], e["decision"]) for e in main._last_state["evs"]][-1] == ("Car", "charge")
    if mode in ("manual", "off"):
        assert {c[1] for c in car.calls} == {CAR2}     # nothing else touched
    assert press(0) == 200
    if mode in ("manual", "off"):
        assert car.st[CAR2] == "off"


@pytest.mark.parametrize("eid,val", [("sensor.car", "80"), ("binary_sensor.plug", "off")])
def test_car_charge_ends_when_done(car, eid, val):
    s = car("manual", evs=EVS)
    to_car()
    car.st[eid] = val
    cycle()
    assert (car.st[CAR2], s.force_action) == ("off", "")
    assert to_car() == 400


@pytest.mark.parametrize("planned,grid,surplus,expected", [
    ("discharge", False, 0, "standby"),      # don't force the battery into the car
    ("charge", False, 3000, "idle"),         # the car takes the solar
    ("charge", False, 9000, "charge"),       # enough solar for both
    ("charge", True, 0, "charge"),           # planned cheap grid charge goes on
])
def test_battery_while_the_car_charges_on_request(planned, grid, surplus, expected):
    s = EmsSettings(force_ev=CAR2, force_until="2030-01-01T10:00:00")
    ev = main.EvSnapshot(name="Car", charger_switch=CAR2, power_w=5000)
    snap = main.EmsSnapshot(scheduled_battery=planned, scheduled_grid_charge=grid)
    d = EmsDecision(battery=planned, solar_surplus_w=surplus)
    main._force_car(s, snap, d, [ev])
    assert d.battery == expected


def test_charger_the_user_had_on_stays_on(car):
    car("manual", evs=EVS)
    car.st[CAR2] = "on"
    to_car()
    press(0)
    assert car.st[CAR2] == "on"


def test_dashboard_page_can_be_served():
    assert asyncio.run(main.dashboard()).status_code == 200     # encodes as UTF-8


# ── Unplugged: the charger is not locked ─────────────────────────────────────

@pytest.mark.parametrize("mode", ["auto", "eco", "cheap"])
@pytest.mark.parametrize("soc", ["40", "80"])
def test_unplugged_charger_is_released_then_controlled_again(car, mode, soc):
    car(mode, evs=EVS[1:])
    car.st.update({"binary_sensor.plug": "off", "sensor.car_w": "0", "sensor.car": soc})
    cycle()
    assert car.st[CAR2] == "on"
    cycle()
    assert car.calls.count(("turn_on", CAR2)) == 1      # not re-sent every cycle
    car.st["binary_sensor.plug"] = "on"
    main._optimizer._ev_urgent = lambda ev, now: False
    main._optimizer._within_ev_window = lambda ev, now: False
    cycle()
    assert car.st[CAR2] == "off"                        # plugged: paused right away


@pytest.mark.parametrize("plug,power", [("unavailable", "0"), ("awaiting_start", "0"), ("off", "5000")])
def test_charger_not_released_when_unplugged_is_uncertain(car, plug, power):
    car("auto", evs=EVS[1:])
    car.st.update({CAR2: "on", "binary_sensor.plug": plug, "sensor.car_w": power})
    cycle()
    assert car.st[CAR2] == "off"


@pytest.mark.parametrize("mode", ["manual", "off"])
def test_unplugged_charger_untouched_in_manual_and_off(car, mode):
    car(mode, evs=EVS[1:])
    car.st.update({"binary_sensor.plug": "off", "sensor.car_w": "0"})
    cycle()
    assert car.calls == []


# ── Goal (target SOC, departure) read from the car ───────────────────────────

GOAL = [{**EVS[1], "target_soc_entity": "number.limit", "departure_entity": "sensor.dep"}]


def goal():
    cycle()
    ev = main._last_state["evs"][0]
    return ev["target_soc"], ev["departure"]


def test_goal_follows_the_car_and_survives_an_outage(car, monkeypatch):
    monkeypatch.setattr(main, "_ev_goal_last", {})
    car("auto", evs=GOAL)
    assert goal() == (80, "07:00")                       # car gave nothing yet
    car.st.update({"number.limit": "60", "sensor.dep": "08:30:00"})
    assert goal() == (60, "08:30")
    car.st.update({"number.limit": "unavailable", "sensor.dep": "unknown"})
    assert goal() == (60, "08:30")
    car.st.update({"number.limit": "70", "sensor.car": "65"})
    assert goal()[0] == 70
    car.st["sensor.car"] = "70"
    cycle()
    assert main._last_state["evs"][0]["reason"] == "target SOC reached"


@pytest.mark.parametrize("state,expected", [
    ("7:05", "07:05"), ("07:05", "07:05"), ("2027-01-02 06:45:00", "06:45"),
    ("unavailable", None), ("unknown", None), ("", None), ("25:00", None),
])
def test_parse_departure(state, expected):
    assert main.parse_departure(state) == expected


def test_parse_departure_converts_to_local_time():
    utc = "2027-01-02T06:45:00+00:00"
    assert main.parse_departure(utc) == datetime.fromisoformat(utc).astimezone().strftime("%H:%M")


@pytest.mark.parametrize("state", ["unknown", "0", "nan", "120", ""])
def test_parse_target_rejects_invalid(state):
    assert main.parse_target_soc(state) is None
