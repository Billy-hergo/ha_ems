"""
24h battery schedule optimizer for HA EMS.

Given solar / consumption forecasts and EPEX day-ahead prices, produces a
battery plan at 15-minute resolution that minimises the electricity bill.

Algorithm: dynamic programming over a discretised state of charge.

For every slot t and every reachable stored energy e, we know the cheapest
cost to reach the end of the horizon from (t, e). Each transition e -> e'
corresponds to a battery power (charging pays a one-way efficiency loss when
storing, discharging pays it again when delivering), which, combined with the
forecast house load and solar production, gives the grid exchange of the slot
and therefore its cost at the effective buy / sell price (``a × EPEX + b``).

Compared with a "cheapest N hours" heuristic this:
  * only grid-charges when the price spread actually covers round-trip losses
    and battery wear;
  * decides between storing solar and exporting it using the real sell price;
  * keeps energy in the battery ("standby") for the most expensive slots
    instead of spending it as soon as the house needs power;
  * follows the native 15-minute EPEX resolution.

The problem has ~96 slots × ~200 SOC levels: the DP runs in well under a
second in pure Python, without any numerical dependency (scipy/numpy would be
heavy on a Raspberry Pi add-on image).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

_LOGGER = logging.getLogger(__name__)

EFFICIENCY = 0.92        # default one-way efficiency (≈ 85 % round-trip)
SLOT_MINUTES = 15        # native EPEX day-ahead resolution since Oct 2025
HORIZON_HOURS = 24
SOC_LEVELS = 200         # discretisation of the usable energy window
_MIN_ACTION_KW = 0.05    # below this a battery power is treated as zero
_INF = float("inf")
# Smallest grid power a planned charge may draw. The battery is driven by
# on/off switches, not a power setpoint: a 0.1 kW top-up from the grid cannot
# be carried out as planned, so the planner charges from the grid with at
# least this much or not at all (a solar charge draws nothing from the grid).
MIN_GRID_CHARGE_KW = 0.2
_GRID_EPS_KW = 1e-6


@dataclass
class ScheduleSlot:
    hour: datetime                       # slot start (naive local time)
    minutes: int = SLOT_MINUTES          # slot length (first slot may be shorter)
    solar_forecast_w: float = 0.0
    consumption_forecast_w: float = 0.0
    epex_buy_price: Optional[float] = None
    epex_sell_price: Optional[float] = None
    battery_action: str = "idle"         # charge / discharge / standby / idle
    battery_kw: float = 0.0              # |battery power| on the AC side
    soc_end_pct: Optional[float] = None  # planned SOC at the end of the slot
    grid_kw: float = 0.0                 # planned grid exchange (+ import / − export)
    cost_eur: float = 0.0                # planned grid cost of the slot
    baseline_cost_eur: float = 0.0       # same slot without any battery
    grid_charge: bool = False            # planned charge draws from the grid
    reason: str = ""

    @property
    def end(self) -> datetime:
        return self.hour + timedelta(minutes=self.minutes)

    @property
    def net_solar_w(self) -> float:
        return max(0.0, self.solar_forecast_w - self.consumption_forecast_w)

    @property
    def grid_needed_w(self) -> float:
        return max(0.0, self.consumption_forecast_w - self.solar_forecast_w)


def _grid_cost(net_kw: float, buy: float, sell: float, dt_h: float) -> float:
    if net_kw >= 0:
        return net_kw * buy * dt_h
    return net_kw * sell * dt_h   # negative: revenue


def build_schedule(
    now: datetime,
    solar_forecast: dict,
    consumption_forecast: dict,
    epex_buy_prices: list,
    epex_sell_prices: list,
    battery_soc_pct: float,
    battery_capacity_kwh: float,
    battery_min_soc: float,
    battery_max_soc: float,
    battery_max_charge_kw: float,
    battery_max_discharge_kw: float,
    efficiency: float = EFFICIENCY,
    cycle_cost_eur_kwh: float = 0.0,
    allow_battery_export: bool = False,
    terminal_value_eur_kwh: Optional[float] = None,
    horizon_hours: int = HORIZON_HOURS,
    slot_minutes: int = SLOT_MINUTES,
) -> list:
    """Build and return a list[ScheduleSlot] covering the next `horizon_hours`.

    Prices are lists of ``{"start", "end", "price_eur_kwh"}`` in UTC; forecasts
    are ``{"YYYY-MM-DDTHH:00": watts}`` keyed on naive local hours.

    The plan stops at the last slot with a known buy price. Without any price
    the slots are returned idle (nothing to optimise against).
    """
    if battery_capacity_kwh <= 0:
        return []

    eta = min(1.0, max(0.5, float(efficiency)))
    cap = float(battery_capacity_kwh)

    # ── Slots ───────────────────────────────────────────────────────────────
    start = now.replace(second=0, microsecond=0)
    start = start.replace(minute=start.minute - start.minute % slot_minutes)
    n_slots = horizon_hours * 60 // slot_minutes
    slots: list[ScheduleSlot] = []
    for i in range(n_slots):
        t0 = start + timedelta(minutes=i * slot_minutes)
        key = t0.strftime("%Y-%m-%dT%H:00")
        slots.append(ScheduleSlot(
            hour=t0,
            solar_forecast_w=float(solar_forecast.get(key, 0.0)),
            consumption_forecast_w=float(consumption_forecast.get(key, 500.0)),
            epex_buy_price=_price_at(epex_buy_prices, t0),
            epex_sell_price=_price_at(epex_sell_prices, t0),
        ))

    # Plan only over the slots we have a buy price for (contiguous from now).
    n_plan = 0
    for s in slots:
        if s.epex_buy_price is None:
            break
        n_plan += 1
    if n_plan == 0:
        for s in slots:
            s.reason = "No price data"
        return slots
    plan = slots[:n_plan]
    tail = slots[n_plan:]

    # Effective slot durations (the current slot is partly over).
    dts = []
    for i, s in enumerate(plan):
        if i == 0:
            remaining = (s.end - now).total_seconds() / 3600.0
            dts.append(max(remaining, 1.0 / 60.0))
        else:
            dts.append(s.minutes / 60.0)

    # ── SOC grid (kWh stored) ───────────────────────────────────────────────
    soc0 = float(battery_soc_pct)
    lo_pct = min(float(battery_min_soc), soc0)
    hi_pct = max(float(battery_max_soc), soc0)
    e_lo = lo_pct / 100.0 * cap
    e_hi = hi_pct / 100.0 * cap
    if e_hi - e_lo < 1e-6:
        e_hi = e_lo + 1e-3
    step = (e_hi - e_lo) / SOC_LEVELS
    energies = [e_lo + k * step for k in range(SOC_LEVELS + 1)]
    n_states = len(energies)
    e_min_allowed = float(battery_min_soc) / 100.0 * cap - 1e-9
    e_max_allowed = float(battery_max_soc) / 100.0 * cap + 1e-9
    k0 = min(n_states - 1, max(0, int(round((soc0 / 100.0 * cap - e_lo) / step))))

    # Value of energy left at the end of the horizon. It will at least displace
    # a purchase at the cheapest price seen (net of the discharge loss). Kept
    # deliberately low: the plan is rebuilt every 15 minutes (receding
    # horizon), so energy is never "stranded" — but a high value would make the
    # planner hoard energy or fill the battery from the grid for nothing.
    buys = [s.epex_buy_price for s in plan]
    sells = [s.epex_sell_price or 0.0 for s in plan]
    if terminal_value_eur_kwh is None:
        terminal_value_eur_kwh = max(0.0, min(buys) * eta - cycle_cost_eur_kwh)

    # ── Backward DP ─────────────────────────────────────────────────────────
    # value[k] = min cost from current slot to the end, starting at energies[k]
    value = [-(terminal_value_eur_kwh * (e - e_lo)) for e in energies]
    choice: list[list[int]] = [[0] * n_states for _ in range(n_plan)]

    for t in range(n_plan - 1, -1, -1):
        s = plan[t]
        dt = dts[t]
        load = s.consumption_forecast_w / 1000.0
        solar = s.solar_forecast_w / 1000.0
        base_net = load - solar
        deficit = max(0.0, base_net)
        surplus = max(0.0, -base_net)
        buy = buys[t]
        sell = sells[t]
        max_up = int(battery_max_charge_kw * dt * eta / step + 1e-9)
        max_dn = int(battery_max_discharge_kw * dt / eta / step + 1e-9)
        new_value = [_INF] * n_states
        row = choice[t]
        for k in range(n_states):
            best = _INF
            best_j = k
            j_lo = max(0, k - max_dn)
            j_hi = min(n_states - 1, k + max_up)
            for j in range(j_lo, j_hi + 1):
                if j > k and energies[j] > e_max_allowed:
                    break
                if j < k and energies[j] < e_min_allowed:
                    continue
                v_next = value[j]
                if v_next == _INF:
                    continue
                delta = (j - k) * step
                if delta >= 0:
                    p_bat = delta / (eta * dt)
                    grid_part = p_bat - surplus
                    if _GRID_EPS_KW < grid_part < MIN_GRID_CHARGE_KW:
                        continue
                    wear = 0.0
                else:
                    p_bat = delta * eta / dt          # negative: discharging
                    if not allow_battery_export and -p_bat > deficit + 1e-9:
                        continue
                    wear = -delta * cycle_cost_eur_kwh
                net = base_net + p_bat
                c = _grid_cost(net, buy, sell, dt) + wear + 1e-7 * abs(j - k)
                tot = c + v_next
                if tot < best:
                    best = tot
                    best_j = j
            new_value[k] = best
            row[k] = best_j
        value = new_value

    # ── Forward pass: extract the plan ──────────────────────────────────────
    k = k0
    for t, s in enumerate(plan):
        dt = dts[t]
        j = choice[t][k]
        delta = (j - k) * step
        p_bat = delta / (eta * dt) if delta >= 0 else delta * eta / dt
        if abs(p_bat) < _MIN_ACTION_KW:
            p_bat = 0.0
        load = s.consumption_forecast_w / 1000.0
        solar = s.solar_forecast_w / 1000.0
        base_net = load - solar
        net = base_net + p_bat
        buy = buys[t]
        sell = sells[t]
        s.grid_kw = round(net, 3)
        s.cost_eur = round(_grid_cost(net, buy, sell, dt), 4)
        s.baseline_cost_eur = round(_grid_cost(base_net, buy, sell, dt), 4)
        s.soc_end_pct = round(energies[j] / cap * 100.0, 1)
        s.battery_kw = round(abs(p_bat), 2)

        if p_bat > 0:
            s.battery_action = "charge"
            from_solar = min(p_bat, max(0.0, -base_net))
            # Any grid share is a real grid charge (≥ MIN_GRID_CHARGE_KW, see
            # the DP): flag it so it runs even without a live solar surplus.
            s.grid_charge = p_bat - from_solar > _GRID_EPS_KW
            if s.grid_charge:
                s.reason = f"Grid charge at {buy:.4f} €/kWh — cheaper than later use"
            else:
                s.reason = f"Store solar surplus (export only pays {sell:.4f} €/kWh)"
        elif p_bat < 0:
            s.battery_action = "discharge"
            if net < -_MIN_ACTION_KW and base_net < -p_bat:
                s.reason = f"Battery export at {sell:.4f} €/kWh"
            else:
                s.reason = f"Battery covers home load ({buy:.4f} €/kWh)"
        elif deficit_kw(s) > 0.2 and energies[k] > e_min_allowed + step:
            s.battery_action = "standby"
            s.reason = f"Hold charge for pricier slots (now {buy:.4f} €/kWh)"
        else:
            s.battery_action = "idle"
            if energies[k] >= e_max_allowed - step and base_net < 0:
                s.reason = "Battery full — solar surplus to grid"
            elif deficit_kw(s) > 0.2:
                s.reason = "Battery at minimum SOC"
            else:
                s.reason = "No action needed"
        k = j

    for s in tail:
        s.battery_action = "idle"
        s.reason = "Beyond known prices"

    _LOGGER.info(
        "Schedule: %d slots (%d priced) · charge=%d · discharge=%d · standby=%d · "
        "cost %.2f € vs %.2f € without battery",
        len(slots), n_plan,
        sum(1 for s in plan if s.battery_action == "charge"),
        sum(1 for s in plan if s.battery_action == "discharge"),
        sum(1 for s in plan if s.battery_action == "standby"),
        sum(s.cost_eur for s in plan), sum(s.baseline_cost_eur for s in plan),
    )
    return slots


def deficit_kw(slot: ScheduleSlot) -> float:
    return slot.grid_needed_w / 1000.0


def plan_summary(schedule: list) -> dict:
    """Expected cost of the plan vs. the same horizon without a battery."""
    priced = [s for s in schedule if s.epex_buy_price is not None]
    cost = sum(s.cost_eur for s in priced)
    base = sum(s.baseline_cost_eur for s in priced)
    return {
        "planned_cost_eur": round(cost, 2),
        "baseline_cost_eur": round(base, 2),
        "savings_eur": round(base - cost, 2),
        "priced_slots": len(priced),
        "end_soc_pct": priced[-1].soc_end_pct if priced else None,
    }


EV_CHARGER_EFFICIENCY = 0.9   # AC grid → car battery
EV_PLAN_MARGIN = 1.15         # plan a bit more: chargers taper near full


def next_departure(now: datetime, departure_hhmm: str) -> Optional[datetime]:
    try:
        h, m = map(int, departure_hhmm.split(":"))
    except (ValueError, AttributeError):
        return None
    dep = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if dep <= now:
        dep += timedelta(days=1)
    return dep


def plan_ev_charging(schedule: list, now: datetime, soc_pct: Optional[float],
                     target_soc: float, capacity_kwh: float, max_charge_w: float,
                     departure_hhmm: str) -> Optional[set]:
    """Choose the cheapest slots to charge an EV before its departure.

    Each priced slot between now and departure is given the marginal cost of
    running the charger there, from the battery plan: solar that the plan would
    export is worth only the sell price, the rest costs the buy price. The
    cheapest slots are picked until the energy needed (plus a taper margin) is
    covered. Returns the set of chosen slot start times (empty: nothing needed),
    or None when it cannot plan (no SOC, no prices) — the caller then falls
    back to its simple rules.
    """
    if soc_pct is None or capacity_kwh <= 0 or max_charge_w <= 0:
        return None
    need_kwh = max(0.0, target_soc - soc_pct) / 100.0 * capacity_kwh
    if need_kwh <= 0.05:
        return set()
    need_kwh = need_kwh / EV_CHARGER_EFFICIENCY * EV_PLAN_MARGIN
    dep = next_departure(now, departure_hhmm)
    if dep is None:
        return None
    priced_end = max((s.end for s in schedule or [] if s.epex_buy_price is not None),
                     default=None)
    if priced_end is None or priced_end < dep:
        # Prices up to departure are not known yet (tomorrow's are published
        # around 13:00): don't commit to today's prices, wait for them.
        return None
    max_kw = max_charge_w / 1000.0
    cands = []
    for s in schedule or []:
        if s.epex_buy_price is None or s.end <= now or s.hour >= dep:
            continue
        start = max(s.hour, now)
        end = min(s.end, dep)
        dt = (end - start).total_seconds() / 3600.0
        if dt <= 0:
            continue
        export_kw = max(0.0, -s.grid_kw)
        sell = s.epex_sell_price if s.epex_sell_price is not None else 0.0
        free = min(export_kw, max_kw)
        cost = (free * sell + (max_kw - free) * s.epex_buy_price) / max_kw
        cands.append((cost, s.hour, max_kw * dt))
    if not cands:
        return None
    chosen, got = set(), 0.0
    for cost, start, kwh in sorted(cands):
        if got >= need_kwh:
            break
        chosen.add(start)
        got += kwh
    return chosen


def current_scheduled_action(schedule: list, now: datetime) -> Optional[ScheduleSlot]:
    """Return the ScheduleSlot covering `now`, or None (no plan / plan expired)."""
    for slot in schedule or []:
        if slot.hour <= now < slot.end and slot.epex_buy_price is not None:
            return slot
    return None


def _price_at(prices: list, dt: datetime) -> Optional[float]:
    """Find the effective price list entry covering datetime dt.

    `dt` is a naive *local* datetime (from datetime.now()); EPEX price
    boundaries are stored in UTC. We must convert local→UTC properly instead
    of merely labelling the local time as UTC, otherwise prices are shifted by
    the local UTC offset (1–2 h in Belgium) and misaligned with the slots.
    """
    if not prices:
        return None
    try:
        # astimezone() on a naive datetime interprets it as system local time
        # (the add-on container TZ = the HA-configured timezone) and converts
        # to UTC. If dt is already tz-aware this is still correct.
        dt_utc = dt.astimezone(timezone.utc)
        for p in prices:
            start = datetime.fromisoformat(p["start"].replace("Z", "+00:00"))
            end   = datetime.fromisoformat(p["end"].replace("Z", "+00:00"))
            if start <= dt_utc < end:
                return float(p.get("price_eur_kwh", p.get("price", 0)))
    except Exception:
        pass
    return None
