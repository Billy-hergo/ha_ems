"""Tests for the 24h battery planner (scheduler.py)."""
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

import scheduler
from scheduler import build_schedule, current_scheduled_action, plan_summary

NOW = datetime(2026, 6, 17, 0, 0)          # naive local == UTC under TZ=UTC
START_UTC = datetime(2026, 6, 17, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _utc_tz():
    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def _prices(fn, n=24, minutes=60):
    """Price slots in UTC ISO form; fn(index) -> price."""
    out = []
    for i in range(n * 60 // minutes):
        s = START_UTC + timedelta(minutes=i * minutes)
        out.append({
            "start": s.isoformat(),
            "end": (s + timedelta(minutes=minutes)).isoformat(),
            "price_eur_kwh": fn(i),
        })
    return out


def _hourly(fn):
    return {(NOW + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00"): fn(h) for h in range(24)}


def _build(**kw):
    args = dict(
        now=NOW, solar_forecast={}, consumption_forecast={},
        epex_buy_prices=[], epex_sell_prices=[], battery_soc_pct=50,
        battery_capacity_kwh=10, battery_min_soc=10, battery_max_soc=95,
        battery_max_charge_kw=3, battery_max_discharge_kw=3,
    )
    args.update(kw)
    return build_schedule(**args)


def test_zero_capacity_returns_empty():
    assert _build(battery_capacity_kwh=0) == []


def test_quarter_hour_slots_all_idle_without_prices():
    slots = _build()
    assert len(slots) == 96
    assert all(s.minutes == 15 for s in slots)
    assert all(s.battery_action == "idle" for s in slots)


def test_grid_charges_in_cheapest_hour_when_spread_is_large():
    buy = _prices(lambda h: 0.01 if h == 3 else 0.30)
    slots = _build(epex_buy_prices=buy, battery_soc_pct=10)
    charging = [s for s in slots if s.battery_action == "charge"]
    assert charging, "a 0.01 vs 0.30 €/kWh spread must trigger grid charging"
    assert {s.hour.hour for s in charging} == {3}
    # The stored energy is then used to cover the (default 500 W) house load.
    assert any(s.battery_action == "discharge" for s in slots if s.hour.hour > 3)


def test_no_grid_charge_when_spread_does_not_cover_losses():
    # 0.19 vs 0.20: an ~85 % round trip loses money — the old greedy planner
    # would still have charged in the "cheapest N slots".
    buy = _prices(lambda h: 0.19 if h == 3 else 0.20)
    slots = _build(epex_buy_prices=buy, battery_soc_pct=10)
    assert not any(s.battery_action == "charge" and s.grid_kw > 0.6 for s in slots)


def test_no_night_grid_charge_when_solar_covers_battery():
    # The battery already holds enough for the night; the midday solar surplus
    # refills it, so buying at night (even cheaper) would only waste solar.
    solar = _hourly(lambda h: 6000 if 9 <= h <= 16 else 0)
    buy = _prices(lambda h: 0.15 if h == 2 else 0.25)
    slots = _build(solar_forecast=solar, epex_buy_prices=buy, battery_soc_pct=90)
    night = [s for s in slots if s.battery_action == "charge" and s.solar_forecast_w == 0]
    assert night == []


def test_holds_charge_for_expensive_evening():
    buy = _prices(lambda h: 0.50 if 18 <= h <= 21 else 0.25)
    load = _hourly(lambda h: 2000 if 18 <= h <= 21 else 500)
    slots = _build(epex_buy_prices=buy, consumption_forecast=load,
                   battery_capacity_kwh=5, battery_soc_pct=60)
    morning = [s for s in slots if s.hour.hour < 6]
    evening = [s for s in slots if 18 <= s.hour.hour <= 21]
    assert not any(s.battery_action == "discharge" for s in morning)
    assert any(s.battery_action == "standby" for s in slots if s.hour.hour < 18)
    assert any(s.battery_action == "discharge" for s in evening)


def test_battery_export_only_when_allowed():
    buy = _prices(lambda h: 0.30)
    sell = _prices(lambda h: 0.60 if h == 12 else 0.0)
    kw = dict(epex_buy_prices=buy, epex_sell_prices=sell, battery_soc_pct=90,
              consumption_forecast=_hourly(lambda h: 0))
    no_export = _build(**kw)
    assert all(s.grid_kw >= -0.2 for s in no_export)
    export = _build(allow_battery_export=True, **kw)
    assert any(s.grid_kw < -1 and s.hour.hour == 12 for s in export)


def test_respects_soc_bounds_and_power_limits():
    buy = _prices(lambda i: 0.05 if (i // 4) % 6 == 0 else 0.40, minutes=15)
    slots = _build(epex_buy_prices=buy, battery_max_charge_kw=2, battery_max_discharge_kw=2.5)
    for s in slots:
        assert 10 - 1e-6 <= s.soc_end_pct <= 95 + 1e-6
        if s.battery_action == "charge":
            assert s.battery_kw <= 2 + 1e-6
        if s.battery_action == "discharge":
            assert s.battery_kw <= 2.5 + 1e-6


def test_plan_never_costs_more_than_no_battery():
    buy = _prices(lambda i: 0.10 + 0.3 * ((i * 7) % 11) / 10, minutes=15)
    sell = _prices(lambda i: 0.05, minutes=15)
    solar = _hourly(lambda h: max(0, 4000 - 600 * abs(h - 13)))
    slots = _build(epex_buy_prices=buy, epex_sell_prices=sell, solar_forecast=solar,
                   terminal_value_eur_kwh=0.0)
    summ = plan_summary(slots)
    assert summ["priced_slots"] == 96
    assert summ["savings_eur"] >= -0.01


def test_uses_quarter_hour_prices():
    # Only the 03:30–03:45 quarter is cheap.
    cheap_idx = 3 * 4 + 2
    buy = _prices(lambda i: 0.01 if i == cheap_idx else 0.40, minutes=15)
    slots = _build(epex_buy_prices=buy, battery_soc_pct=10)
    charging = [s for s in slots if s.battery_action == "charge"]
    assert [(s.hour.hour, s.hour.minute) for s in charging] == [(3, 30)]


def test_plan_stops_at_last_known_price():
    buy = _prices(lambda h: 0.2, n=10)
    slots = _build(epex_buy_prices=buy)
    assert sum(1 for s in slots if s.epex_buy_price is not None) == 40
    assert all(s.reason == "Beyond known prices" for s in slots[40:])


def test_current_scheduled_action_finds_quarter():
    buy = _prices(lambda h: 0.2)
    slots = _build(epex_buy_prices=buy)
    slot = current_scheduled_action(slots, datetime(2026, 6, 17, 5, 37))
    assert (slot.hour.hour, slot.hour.minute) == (5, 30)
    assert current_scheduled_action(slots, datetime(2026, 6, 19, 0, 0)) is None


def test_first_slot_starts_at_current_quarter():
    buy = _prices(lambda h: 0.2)
    slots = _build(now=datetime(2026, 6, 17, 7, 52), epex_buy_prices=buy)
    assert (slots[0].hour.hour, slots[0].hour.minute) == (7, 45)


def test_price_at_converts_local_to_utc():
    """The TZ fix: a naive *local* hour must map to the correct UTC price slot."""
    os.environ["TZ"] = "Europe/Brussels"
    time.tzset()
    base = datetime(2026, 6, 17, 0, 0, tzinfo=timezone.utc)
    prices = [{
        "start": (base + timedelta(hours=h)).isoformat(),
        "end": (base + timedelta(hours=h + 1)).isoformat(),
        "price_eur_kwh": float(h),  # price encodes the UTC hour
    } for h in range(24)]
    # Summer in Brussels is CEST (UTC+2): local 14:00 -> 12:00 UTC -> price 12.0
    assert scheduler._price_at(prices, datetime(2026, 6, 17, 14, 0)) == 12.0


# ── EV charging plan ─────────────────────────────────────────────────────────

from scheduler import plan_ev_charging


def test_ev_plan_picks_cheapest_slots_before_departure():
    buy = _prices(lambda h: 0.10 if h in (2, 3) else 0.30)
    slots = _build(epex_buy_prices=buy, now=datetime(2026, 6, 17, 0, 0))
    chosen = plan_ev_charging(slots, datetime(2026, 6, 17, 0, 0), soc_pct=50, target_soc=70,
                              capacity_kwh=50, max_charge_w=7400, departure_hhmm="07:00")
    # 10 kWh / 0.9 × 1.15 ≈ 12.8 kWh at 7.4 kW → 7 quarters, all at 02:00–03:59
    assert chosen and all(t.hour in (2, 3) for t in chosen)
    assert len(chosen) == 7


def test_ev_plan_uses_solar_that_would_be_exported():
    buy = _prices(lambda h: 0.30)
    sell = _prices(lambda h: 0.02)
    solar = _hourly(lambda h: 8000 if 11 <= h <= 14 else 0)
    slots = _build(epex_buy_prices=buy, epex_sell_prices=sell, solar_forecast=solar,
                   battery_soc_pct=95)
    chosen = plan_ev_charging(slots, datetime(2026, 6, 17, 0, 0), soc_pct=60, target_soc=70,
                              capacity_kwh=40, max_charge_w=3700, departure_hhmm="18:00")
    assert chosen and all(11 <= t.hour <= 14 for t in chosen)


def test_ev_plan_nothing_needed_or_unknown():
    buy = _prices(lambda h: 0.2)
    slots = _build(epex_buy_prices=buy)
    now = datetime(2026, 6, 17, 0, 0)
    assert plan_ev_charging(slots, now, 80, 80, 40, 7400, "07:00") == set()
    assert plan_ev_charging(slots, now, None, 80, 40, 7400, "07:00") is None


def test_ev_plan_waits_when_prices_do_not_reach_departure():
    buy = _prices(lambda h: 0.2, n=6)            # prices known until 06:00 only
    slots = _build(epex_buy_prices=buy)
    assert plan_ev_charging(slots, datetime(2026, 6, 17, 0, 0), 40, 80, 40, 7400, "07:00") is None


def _grid_part_kw(s):
    """Grid share of a planned battery charge (kW), solar surplus first."""
    surplus = max(0.0, (s.solar_forecast_w - s.consumption_forecast_w) / 1000.0)
    return max(0.0, s.battery_kw - surplus)


def test_no_tiny_grid_charge_mislabelled_as_solar():
    # Regression: a marginal night top-up of one SOC step (~0.19 kW, ~50 Wh)
    # was planned at 03:00 with no sun, labelled "Store solar surplus" (grid
    # share under the 0.2 kW flag threshold) and therefore never executed.
    # A charge too small to run (the battery is driven by on/off switches) is
    # not planned at all; any planned grid charge is flagged as such.
    buy = _prices(lambda i: 0.17 if i == 12 else (0.30 if i == 32 else 0.19), minutes=15)
    slots = _build(epex_buy_prices=buy, battery_soc_pct=10,
                   consumption_forecast=_hourly(lambda h: 250))
    for s in slots:
        if s.battery_action != "charge":
            continue
        grid = _grid_part_kw(s)
        assert grid >= scheduler.MIN_GRID_CHARGE_KW - 1e-6, s
        assert s.grid_charge, s
        assert not s.reason.startswith("Store solar"), s


def test_grid_part_of_any_charge_is_zero_or_runnable():
    # Mixed slots too: a solar charge never leans on a sliver of grid power.
    solar = _hourly(lambda h: 900 if 10 <= h <= 14 else 0)
    load = _hourly(lambda h: 400 if 17 <= h <= 21 else 250)
    buy = _prices(lambda i: 0.17 if i < 24 else (0.26 if 68 <= i < 84 else 0.21), minutes=15)
    slots = _build(epex_buy_prices=buy, solar_forecast=solar, consumption_forecast=load,
                   battery_soc_pct=12, cycle_cost_eur_kwh=0.02)
    for s in slots:
        if s.battery_action != "charge":
            continue
        grid = _grid_part_kw(s)
        assert grid < 1e-6 or grid >= scheduler.MIN_GRID_CHARGE_KW - 1e-6, s
        assert s.grid_charge == (grid >= 1e-6), s
