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


# ── EV charging ──────────────────────────────────────────────────────────────

from datetime import timedelta

from optimizer import ev_load_w


def _ev(**kw):
    base = dict(name="Car", charger_switch="switch.car", soc_pct=40, target_soc=80,
                departure_time="07:00", max_charge_w=7400, capacity_kwh=60,
                connected=True, min_charge_w=1400)
    base.update(kw)
    return EvSnapshot(**base)


def _snap(ev, **kw):
    base = dict(mode="auto", now=datetime(2026, 6, 17, 12, 0), evs=[ev],
                battery_soc_pct=50, scheduled_battery="idle")
    base.update(kw)
    return EmsSnapshot(**base)


def test_small_surplus_does_not_start_a_7kw_charge():
    ev = _ev()
    d = EmsOptimizer().decide(_snap(ev, solar_power_w=1000, house_power_w=500))
    assert d.ev_decisions[0]["decision"] == opt.EV_PAUSE


def test_ev_on_surplus_does_not_flap_when_house_sensor_includes_it():
    o = EmsOptimizer()
    ev = _ev()
    d = o.decide(_snap(ev, solar_power_w=5000, house_power_w=500))
    assert d.ev_decisions[0]["decision"] == opt.EV_CHARGE
    # Next cycle: the house sensor now includes the 4 kW the car draws.
    ev2 = _ev(power_w=4000, switch_on=True)
    d = o.decide(_snap(ev2, solar_power_w=5000, house_power_w=4500,
                       now=datetime(2026, 6, 17, 12, 1)))
    assert d.ev_decisions[0]["decision"] == opt.EV_CHARGE


def test_solar_charge_hysteresis_and_dwell():
    o = EmsOptimizer()
    t0 = datetime(2026, 6, 17, 12, 0)
    o.decide(_snap(_ev(), solar_power_w=3000, house_power_w=500, now=t0))
    # A cloud: surplus drops to 600 W (< 50 % of min) only 2 min later → held.
    d = o.decide(_snap(_ev(switch_on=True, power_w=1400), solar_power_w=1500,
                       house_power_w=2300, now=t0 + timedelta(minutes=2)))
    assert d.ev_decisions[0]["decision"] == opt.EV_CHARGE
    assert "holding" in d.ev_decisions[0]["reason"]
    # After the dwell time it stops.
    d = o.decide(_snap(_ev(switch_on=True, power_w=1400), solar_power_w=1500,
                       house_power_w=2300, now=t0 + timedelta(minutes=6)))
    assert d.ev_decisions[0]["decision"] == opt.EV_PAUSE


def test_unknown_soc_is_not_an_emergency():
    d = EmsOptimizer().decide(_snap(_ev(soc_pct=None), now=datetime(2026, 6, 17, 6, 30)))
    assert "urgent" not in d.reason.lower()


def test_ev_follows_its_cheap_slot_plan():
    d = EmsOptimizer().decide(_snap(_ev(planned_charge=True), now=datetime(2026, 6, 17, 2, 0)))
    assert d.ev_decisions[0]["decision"] == opt.EV_CHARGE
    d = EmsOptimizer().decide(_snap(_ev(planned_charge=False), now=datetime(2026, 6, 17, 22, 0)))
    assert d.ev_decisions[0]["decision"] == opt.EV_PAUSE   # no blind 21:00 window
    assert "cheaper slot" in d.ev_decisions[0]["reason"]


def test_battery_does_not_discharge_into_the_car():
    d = EmsOptimizer().decide(_snap(_ev(planned_charge=True), scheduled_battery="discharge",
                                    now=datetime(2026, 6, 17, 2, 0)))
    assert d.ev_decisions[0]["decision"] == opt.EV_CHARGE
    assert d.battery == opt.BAT_STANDBY


def test_unplugged_car_is_paused():
    d = EmsOptimizer().decide(_snap(_ev(connected=False, planned_charge=True)))
    assert d.ev_decisions[0]["decision"] == opt.EV_PAUSE


def test_ev_load_removed_only_if_house_sensor_includes_it():
    evs = [_ev(power_w=3000)]
    assert ev_load_w(evs, house_w=3500) == 3000      # house includes the car
    assert ev_load_w(evs, house_w=400) == 0.0        # house sensor excludes it


# ── CHEAP mode: N cheapest slots of the next 24 h, then self-consumption ─────

from datetime import timedelta, timezone  # noqa: E402

DAY = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)


def _day_prices(fn, day=DAY):
    """96 quarter-hour EPEX slots of one UTC day; fn(index) -> price."""
    return [{"start": (day + timedelta(minutes=15 * i)).isoformat(),
             "end": (day + timedelta(minutes=15 * (i + 1))).isoformat(),
             "price_eur_kwh": fn(i)} for i in range(96)]


def _night_dip(i):
    # Falls to a minimum at 04:00, rises slowly until 07:00, flat day, and an
    # evening dip — the shape where "N cheapest of what remains" drifts.
    if i < 16:
        return round(0.20 - 0.002 * i, 4)
    if i < 28:
        return round(0.17 + 0.001 * (i - 16), 4)
    if i < 84:
        return 0.22
    return round(0.20 - 0.001 * (i - 84), 4)


def _cheap_snap(now, prices, tomorrow=(), **kw):
    args = dict(mode="cheap", now=now, battery_soc_pct=50, tariff_eur_kwh=0.20,
                cheap_lookahead_slots=4, epex_prices_today=prices,
                epex_prices_tomorrow=list(tomorrow))
    args.update(kw)
    return EmsSnapshot(**args)


def test_cheap_mode_charges_exactly_n_slots_over_a_day():
    # Regression: re-ranking the remaining slots every cycle made the current
    # slot "one of the 4 cheapest left" again and again — hours of grid
    # charging (16 slots on a real December profile) instead of 4.
    o = EmsOptimizer()
    prices = _day_prices(_night_dip)
    charged = []
    for i in range(96):
        now = DAY + timedelta(minutes=15 * i, seconds=30)
        if o.decide(_cheap_snap(now, prices)).battery == opt.BAT_CHARGE:
            charged.append(i)
    assert len(charged) == 4, charged
    assert all(14 <= i <= 18 for i in charged), charged


def test_cheap_mode_looks_into_tomorrow():
    # At 14:00 today is all expensive; tomorrow's night is cheap. The old rule
    # only saw today and charged right away at 0.25.
    o = EmsOptimizer()
    today = _day_prices(lambda i: 0.25)
    tomorrow = _day_prices(lambda i: 0.15 if 12 <= i < 16 else 0.25,
                           day=DAY + timedelta(days=1))
    d = o.decide(_cheap_snap(DAY + timedelta(hours=14), today, tomorrow))
    assert d.battery != opt.BAT_CHARGE
    d = o.decide(_cheap_snap(DAY + timedelta(days=1, hours=3, minutes=5), today, tomorrow))
    assert d.battery == opt.BAT_CHARGE
    assert "cheapest" in d.reason


def test_cheap_mode_covers_home_load_outside_charging_slots():
    d = _decide_cheap_at(12, house_power_w=800)
    assert d.battery == opt.BAT_DISCHARGE
    assert "covers home load" in d.reason


def test_cheap_mode_stores_solar_surplus():
    d = _decide_cheap_at(12, solar_power_w=3000, house_power_w=500)
    assert d.battery == opt.BAT_CHARGE
    assert "solar" in d.reason


def test_cheap_mode_holds_in_a_slot_as_cheap_as_the_charging_ones():
    # Five slots tie at the minimum; only four are chosen. The fifth must not
    # spend the battery at the very price it is being refilled at.
    prices = _day_prices(lambda i: 0.15 if 12 <= i <= 16 else 0.22)
    o = EmsOptimizer()
    o.decide(_cheap_snap(DAY + timedelta(minutes=5), prices))   # selection made at 00:05
    d = o.decide(_cheap_snap(DAY + timedelta(hours=4, minutes=5), prices,
                             house_power_w=800))
    assert d.battery == opt.BAT_STANDBY
    assert "hold" in d.reason


def test_cheap_mode_does_not_discharge_below_min_soc():
    d = _decide_cheap_at(12, house_power_w=800, battery_soc_pct=10, battery_min_soc=10)
    assert d.battery == opt.BAT_IDLE
    assert "minimum" in d.reason


def _decide_cheap_at(hour, **kw):
    prices = _day_prices(_night_dip)
    return EmsOptimizer().decide(_cheap_snap(DAY + timedelta(hours=hour, minutes=5),
                                             prices, **kw))


def test_cheap_selection_survives_a_shorter_price_refresh():
    o = EmsOptimizer()
    today = _day_prices(lambda i: 0.25)
    tomorrow = _day_prices(lambda i: 0.15 if 12 <= i < 16 else 0.25,
                           day=DAY + timedelta(days=1))
    o.decide(_cheap_snap(DAY + timedelta(hours=14), today, tomorrow))
    # A refresh that only returns today's prices must not re-rank today.
    d = o.decide(_cheap_snap(DAY + timedelta(hours=15), today))
    assert d.battery != opt.BAT_CHARGE
    d = o.decide(_cheap_snap(DAY + timedelta(days=1, hours=3, minutes=5), today, tomorrow))
    assert d.battery == opt.BAT_CHARGE
