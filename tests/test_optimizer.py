"""Tests for the reactive decision engine (optimizer.py)."""
from datetime import datetime

import optimizer as opt
from optimizer import EmsOptimizer, EmsSnapshot, EvSnapshot


def _decide(**kwargs):
    return EmsOptimizer().decide(EmsSnapshot(**kwargs))


def test_mode_off_is_idle():
    d = _decide(mode="off")
    assert d.battery == opt.BAT_IDLE
    assert d.reason == "EMS is off"


def test_battery_below_min_forces_charge():
    d = _decide(mode="auto", battery_soc_pct=5, battery_min_soc=10)
    assert d.battery == opt.BAT_CHARGE
    assert "below min" in d.reason.lower()


def test_cheap_tariff_charges():
    d = _decide(mode="auto", battery_soc_pct=50, tariff_eur_kwh=0.05,
                cheap_threshold=0.10)
    assert d.battery == opt.BAT_CHARGE
    assert "cheap" in d.reason.lower()


def test_expensive_tariff_discharges():
    d = _decide(mode="auto", battery_soc_pct=50, tariff_eur_kwh=0.30,
                expensive_threshold=0.25)
    assert d.battery == opt.BAT_DISCHARGE
    assert "expensive" in d.reason.lower()


def test_solar_surplus_charges():
    # No tariff signal; pure solar surplus should drive a charge.
    d = _decide(mode="auto", battery_soc_pct=50,
                solar_power_w=3000, house_power_w=500)
    assert d.battery == opt.BAT_CHARGE
    assert "surplus" in d.reason.lower()


def test_ev_urgent_charges_before_departure():
    now = datetime(2026, 6, 17, 6, 0)
    ev = EvSnapshot(name="Car", charger_switch="switch.car", soc_pct=20,
                    target_soc=80, departure_time="07:00", max_charge_w=7400,
                    capacity_kwh=40, connected=True)
    d = EmsOptimizer().decide(EmsSnapshot(mode="auto", now=now, evs=[ev],
                                          battery_soc_pct=50))
    assert "urgent" in d.reason.lower()
    assert d.ev_decisions[0]["decision"] == opt.EV_CHARGE


def test_cheap_hysteresis_dead_band():
    o = EmsOptimizer()
    snap = EmsSnapshot(cheap_threshold=0.10, cheap_hysteresis=0.01)

    snap.tariff_eur_kwh = 0.09          # below threshold -> becomes cheap
    assert o._update_cheap_state(snap) is True

    snap.tariff_eur_kwh = 0.105         # inside dead-band -> stays cheap
    assert o._update_cheap_state(snap) is True

    snap.tariff_eur_kwh = 0.12          # above threshold + hysteresis -> exits
    assert o._update_cheap_state(snap) is False


# ── Following the 24h plan (single source of truth in AUTO) ──────────────────

def test_plan_overrides_reactive_threshold_rules():
    # Tariff is "cheap" for the old rules, but the plan says hold.
    d = _decide(mode="auto", battery_soc_pct=50, tariff_eur_kwh=0.05,
                cheap_threshold=0.10, scheduled_battery="standby",
                scheduled_reason="Hold charge for pricier slots")
    assert d.battery == opt.BAT_STANDBY
    assert d.reason.startswith("Plan: hold")


def test_plan_idle_is_not_overridden_by_expensive_rule():
    d = _decide(mode="auto", battery_soc_pct=50, tariff_eur_kwh=0.30,
                expensive_threshold=0.25, scheduled_battery="idle")
    assert d.battery == opt.BAT_IDLE


def test_plan_grid_charge_is_followed():
    d = _decide(mode="auto", battery_soc_pct=50, scheduled_battery="charge",
                scheduled_grid_charge=True)
    assert d.battery == opt.BAT_CHARGE


def test_plan_solar_charge_without_real_surplus_does_not_force_grid_charge():
    # Forecast said sun, but a cloud is passing: no forced grid charging.
    d = _decide(mode="auto", battery_soc_pct=50, scheduled_battery="charge",
                scheduled_grid_charge=False, solar_power_w=100, house_power_w=800)
    assert d.battery == opt.BAT_IDLE


def test_unplanned_solar_surplus_is_stored():
    d = _decide(mode="auto", battery_soc_pct=50, scheduled_battery="standby",
                solar_power_w=3000, house_power_w=500)
    assert d.battery == opt.BAT_CHARGE
    assert "unplanned" in d.reason.lower()


def test_plan_discharge_respects_min_soc():
    d = _decide(mode="auto", battery_soc_pct=10, battery_min_soc=10,
                scheduled_battery="discharge")
    assert d.battery == opt.BAT_IDLE


def test_plan_grid_charge_also_charges_ev():
    ev = EvSnapshot(name="Car", charger_switch="switch.car", soc_pct=40,
                    target_soc=80, departure_time="18:00", connected=True)
    d = EmsOptimizer().decide(EmsSnapshot(
        mode="auto", now=datetime(2026, 6, 17, 3, 0), evs=[ev], battery_soc_pct=50,
        scheduled_battery="charge", scheduled_grid_charge=True))
    assert d.ev_decisions[0]["decision"] == opt.EV_CHARGE
