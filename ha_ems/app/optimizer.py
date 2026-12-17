"""
HA EMS -- Decision engine.

In AUTO mode the 24h planner (scheduler.py) decides the battery; this engine
follows the plan with real-time guards (SOC limits, unplanned solar surplus,
EV urgency). The rules below are the fallback when no plan is available.

Three optimizer improvements:
  1. Hysteresis: avoid oscillating near cheap/expensive thresholds by requiring
     the price to cross the threshold plus a configurable dead-band before
     switching state.
  2. EPEX look-ahead: charge during the N cheapest slots of the next 24 h
     (chosen once per day of prices) even if the price is above the static
     cheap_threshold.
  3. EV urgency: if departure is imminent and the SOC gap cannot be covered
     before then, charge regardless of tariff or solar conditions.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

BAT_CHARGE    = "charge"
BAT_DISCHARGE = "discharge"
BAT_STANDBY   = "standby"
BAT_IDLE      = "idle"
EV_CHARGE     = "charge"
EV_PAUSE      = "pause"
MODE_AUTO     = "auto"
MODE_ECO      = "eco"
MODE_CHEAP    = "cheap"
MODE_OFF      = "off"
MODE_MANUAL   = "manual"

_LOGGER = logging.getLogger(__name__)

EV_MIN_DWELL_S = 300        # keep an EV start/stop decision at least 5 min
EV_SOLAR_KEEP_RATIO = 0.5   # keep solar charging while surplus ≥ 50 % of min power
EV_PRESENT_W = 100.0        # measured power above this = EV plugged and charging


def ev_load_w(evs: list, house_w: Optional[float] = None) -> float:
    """Total measured EV charging power to remove from the house load.

    Only removed when the house sensor visibly includes it (house ≥ 90 % of
    the EV power); a house sensor that already excludes the charger is left
    untouched.
    """
    total = sum(max(0.0, ev.power_w or 0.0) for ev in evs
                if isinstance(ev, EvSnapshot) and ev.power_w is not None)
    if house_w is not None and house_w < 0.9 * total:
        return 0.0
    return total


@dataclass
class EvSnapshot:
    name: str = "EV"
    charger_switch: str = ""
    soc_pct: Optional[float] = None
    target_soc: float = 80.0
    departure_time: str = "07:00"
    max_charge_w: float = 7400.0
    capacity_kwh: float = 40.0
    connected: bool = False
    power_w: Optional[float] = None       # measured charging power (if a sensor is set)
    min_charge_w: float = 1400.0          # lowest power the charger runs at (≈ 6 A)
    switch_on: bool = False               # current state of the charger switch
    planned_charge: Optional[bool] = None # EV plan for this slot; None = no plan


@dataclass
class EmsSnapshot:
    solar_power_w: float = 0.0
    grid_power_w: float = 0.0
    house_power_w: Optional[float] = None
    battery_soc_pct: float = 50.0
    battery_min_soc: float = 10.0
    battery_max_soc: float = 95.0
    battery_max_charge_w: float = 3000.0
    battery_max_discharge_w: float = 3000.0
    evs: list = field(default_factory=list)
    tariff_eur_kwh: Optional[float] = None
    cheap_threshold: float = 0.10
    expensive_threshold: float = 0.25
    cheap_hysteresis: float = 0.01
    expensive_hysteresis: float = 0.01
    cheap_lookahead_slots: int = 4
    epex_prices_today: list = field(default_factory=list)
    epex_prices_tomorrow: list = field(default_factory=list)
    mode: str = MODE_AUTO
    now: datetime = field(default_factory=datetime.now)
    scheduled_battery: Optional[str] = None  # from 24h planner
    scheduled_reason: str = ""               # planner's explanation for the slot
    scheduled_grid_charge: bool = False      # planned charge needs grid power


@dataclass
class EmsDecision:
    battery: str = BAT_IDLE
    ev_decisions: list = field(default_factory=list)
    solar_surplus_w: float = 0.0
    net_power_w: float = 0.0
    reason: str = ""

    @property
    def ev(self) -> str:
        if self.ev_decisions:
            return self.ev_decisions[0].get("decision", EV_PAUSE)
        return EV_PAUSE


class EmsOptimizer:

    def __init__(self):
        # Hysteresis state — persists between optimizer cycles
        self._bat_cheap_active: bool = False
        self._bat_expensive_active: bool = False
        # EV name -> (decision, since, reason): for the minimum dwell time
        self._ev_last: dict = {}
        # Cheapest-slot selection, kept until a new day of prices is known
        self._cheap_horizon: Optional[datetime] = None
        self._cheap_n: int = 0
        self._cheap_sel: set = set()
        self._cheap_cutoff: Optional[float] = None

    # ── Public entry point ────────────────────────────────────────────────────

    def decide(self, snap: EmsSnapshot) -> EmsDecision:
        if snap.mode == MODE_OFF:
            return EmsDecision(reason="EMS is off")

        net, surplus = self._compute_net(snap)
        result = EmsDecision(solar_surplus_w=max(surplus, 0), net_power_w=net)

        if snap.mode == MODE_AUTO:
            self._decide_auto(snap, surplus, result)
        elif snap.mode == MODE_ECO:
            self._decide_eco(snap, surplus, result)
        elif snap.mode == MODE_CHEAP:
            self._decide_cheap(snap, surplus, result)

        _LOGGER.debug(
            "EMS decision: battery=%s evs=%s surplus=%.0fW reason=%s",
            result.battery,
            [(d["name"], d["decision"]) for d in result.ev_decisions],
            result.solar_surplus_w,
            result.reason,
        )
        return result

    # ── Hysteresis helpers ────────────────────────────────────────────────────

    def _update_cheap_state(self, snap: EmsSnapshot) -> bool:
        """Return True if tariff is currently 'cheap' (with hysteresis dead-band)."""
        t = snap.tariff_eur_kwh
        if t is None:
            self._bat_cheap_active = False
            return False
        if not self._bat_cheap_active and t <= snap.cheap_threshold:
            self._bat_cheap_active = True
        elif self._bat_cheap_active and t > snap.cheap_threshold + snap.cheap_hysteresis:
            self._bat_cheap_active = False
        return self._bat_cheap_active

    def _update_expensive_state(self, snap: EmsSnapshot) -> bool:
        """Return True if tariff is currently 'expensive' (with hysteresis dead-band)."""
        t = snap.tariff_eur_kwh
        if t is None:
            self._bat_expensive_active = False
            return False
        if not self._bat_expensive_active and t >= snap.expensive_threshold:
            self._bat_expensive_active = True
        elif self._bat_expensive_active and t < snap.expensive_threshold - snap.expensive_hysteresis:
            self._bat_expensive_active = False
        return self._bat_expensive_active

    # ── EPEX look-ahead ───────────────────────────────────────────────────────

    def _cheap_selection(self, snap: EmsSnapshot):
        """Return (current slot, chosen slot starts, cutoff price).

        The N cheapest slots (N = cheap_lookahead_slots) of the next 24 h are
        chosen once, when a new day of prices becomes known (EPEX publishes
        tomorrow's around 13:00), and then kept. Re-ranking "the N cheapest of
        what remains today" every cycle drifts: as the day runs out, the
        current slot is almost always among the cheapest left, and the battery
        ends up charging for hours instead of N slots.

        Slots are (start, end, raw EPEX price) in UTC; (None, set(), None)
        without usable prices.
        """
        n = int(snap.cheap_lookahead_slots or 0)
        slots = []
        for p in list(snap.epex_prices_today or []) + list(snap.epex_prices_tomorrow or []):
            try:
                start = datetime.fromisoformat(p["start"].replace("Z", "+00:00"))
                end = datetime.fromisoformat(p["end"].replace("Z", "+00:00"))
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
                if end.tzinfo is None:
                    end = end.replace(tzinfo=timezone.utc)
                slots.append((start, end, float(p["price_eur_kwh"])))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        if not slots or n <= 0:
            return None, set(), None
        # A naive `now` is local time (as everywhere in the add-on).
        now = snap.now.astimezone(timezone.utc)
        # Re-choose only when the known prices reach further (or N changed):
        # a refresh that briefly returns fewer prices must not re-rank.
        last_end = max(s[1] for s in slots)
        if (self._cheap_horizon is None or last_end > self._cheap_horizon
                or n != self._cheap_n):
            horizon = now + timedelta(hours=24)
            window = [s for s in slots if s[1] > now and s[0] < horizon]
            chosen = sorted(window, key=lambda s: (s[2], s[0]))[:n]
            self._cheap_horizon = last_end
            self._cheap_n = n
            self._cheap_sel = {s[0] for s in chosen}
            self._cheap_cutoff = max((s[2] for s in chosen), default=None)
        current = next((s for s in slots if s[0] <= now < s[1]), None)
        return current, self._cheap_sel, self._cheap_cutoff

    def _current_slot_is_optimal(self, snap: EmsSnapshot) -> bool:
        """True if the current slot is one of the chosen cheapest slots."""
        current, chosen, _ = self._cheap_selection(snap)
        return current is not None and current[0] in chosen

    def _as_cheap_as_charging(self, snap: EmsSnapshot) -> bool:
        """True if the current slot costs no more than the chosen charging
        slots: spending stored energy now would only buy it back at the same
        price, minus the round-trip losses."""
        current, _, cutoff = self._cheap_selection(snap)
        return current is not None and cutoff is not None and current[2] <= cutoff

    # ── EV urgency ────────────────────────────────────────────────────────────

    @staticmethod
    def _ev_urgent(ev: EvSnapshot, now: datetime) -> bool:
        """
        True if we must start charging this EV now to reach target SOC before
        departure, given its capacity and max charge power.
        Adds a 25% safety margin to the estimated charge time.
        """
        if ev.soc_pct is None or not ev.connected:
            return False
        gap = ev.target_soc - ev.soc_pct
        if gap <= 0:
            return False
        max_charge_kw = ev.max_charge_w / 1000.0
        if max_charge_kw <= 0:
            return False
        hours_needed = (gap / 100.0) * ev.capacity_kwh / max_charge_kw
        try:
            dep_h, dep_m = map(int, ev.departure_time.split(":"))
            departure = now.replace(hour=dep_h, minute=dep_m, second=0, microsecond=0)
            if departure <= now:
                departure += timedelta(days=1)
            hours_left = (departure - now).total_seconds() / 3600.0
            return hours_left < hours_needed * 1.25
        except (ValueError, AttributeError):
            return False

    # ── Mode handlers ─────────────────────────────────────────────────────────

    def _decide_auto(self, snap, surplus_w, result):
        is_cheap     = self._update_cheap_state(snap)
        is_expensive = self._update_expensive_state(snap)
        is_optimal   = self._current_slot_is_optimal(snap)
        tariff = snap.tariff_eur_kwh

        # 1. Battery protection
        if snap.battery_soc_pct < snap.battery_min_soc:
            result.battery = BAT_CHARGE
            result.ev_decisions = self._all_evs_pause(snap)
            result.reason = (
                f"Battery below min SOC "
                f"({snap.battery_soc_pct:.0f}% < {snap.battery_min_soc:.0f}%)"
            )
            return

        # 2. EV urgency — must charge now regardless of tariff/surplus
        urgent = [ev for ev in snap.evs
                  if isinstance(ev, EvSnapshot) and self._ev_urgent(ev, snap.now)]
        if urgent:
            result.battery = BAT_IDLE
            result.ev_decisions = self._decide_evs(snap, surplus_w, urgent_set=urgent)
            result.reason = f"EV urgent charge before departure: {', '.join(ev.name for ev in urgent)}"
            return

        # 2b. The 24h optimized plan is the single source of battery decisions.
        # The reactive threshold rules below (3–6) are only a fallback when no
        # plan covers the current slot (no EPEX prices, planner not run yet).
        if snap.scheduled_battery:
            self._follow_schedule(snap, surplus_w, result)
            return

        # 3. Cheap tariff (hysteresis) or look-ahead optimal slot
        if (is_cheap or is_optimal) and snap.battery_soc_pct < snap.battery_max_soc:
            if is_optimal and not is_cheap:
                label = f"look-ahead optimal slot ({tariff:.3f} EUR/kWh)"
            else:
                label = f"cheap tariff ({tariff:.3f} EUR/kWh)"
            result.battery = BAT_CHARGE
            result.ev_decisions = self._decide_evs(snap, surplus_w, grid_ok=True)
            result.reason = f"{label} — grid charging"
            return

        # 4. Solar surplus
        if surplus_w > 200:
            result.battery = (
                BAT_CHARGE if snap.battery_soc_pct < snap.battery_max_soc else BAT_IDLE
            )
            result.reason = (
                f"Solar surplus {surplus_w:.0f}W — charging battery"
                if result.battery == BAT_CHARGE
                else f"Solar surplus {surplus_w:.0f}W — battery full"
            )
            result.ev_decisions = self._decide_evs(snap, surplus_w, use_window=True)
            return

        # 5. Expensive tariff (hysteresis) → discharge battery
        if is_expensive and snap.battery_soc_pct > snap.battery_min_soc:
            result.battery = BAT_DISCHARGE
            result.ev_decisions = self._all_evs_pause(snap)
            result.reason = f"Expensive tariff ({tariff:.3f} EUR/kWh) — discharging battery"
            return

        # 6. EV overnight window
        result.battery = BAT_IDLE
        result.ev_decisions = self._decide_evs(snap, surplus_w, use_window=True)
        if any(d["decision"] == EV_CHARGE for d in result.ev_decisions):
            result.reason = "Charging EVs"
            return

        result.reason = "No action needed"

    def _follow_schedule(self, snap, surplus_w, result):
        """Apply the planned action, with real-time guards.

        Forecasts are never perfect: an unexpected solar surplus is always
        stored (when the plan only said hold/idle), and SOC limits always win.
        """
        plan = snap.scheduled_battery
        soc = snap.battery_soc_pct
        why = f" — {snap.scheduled_reason}" if snap.scheduled_reason else ""
        can_charge = soc < snap.battery_max_soc
        can_discharge = soc > snap.battery_min_soc

        if plan == BAT_CHARGE and can_charge and (snap.scheduled_grid_charge or surplus_w > 200):
            result.battery = BAT_CHARGE
            result.reason = f"Plan: charge{why}"
        elif plan == BAT_DISCHARGE and can_discharge:
            result.battery = BAT_DISCHARGE
            result.reason = f"Plan: discharge{why}"
        elif surplus_w > 200 and can_charge:
            result.battery = BAT_CHARGE
            result.reason = f"Unplanned solar surplus {surplus_w:.0f}W — charging battery"
        elif plan == BAT_STANDBY and can_discharge:
            result.battery = BAT_STANDBY
            result.reason = f"Plan: hold{why}"
        else:
            result.battery = BAT_IDLE
            if plan == BAT_IDLE:
                result.reason = f"Plan: idle{why}"
            elif plan == BAT_CHARGE and can_charge:
                result.reason = "Plan: solar charge, but no surplus right now — idle"
            else:
                result.reason = f"Plan: {plan} not possible at {soc:.0f}% SOC"

        # EVs follow cheap grid charging and real solar surplus; otherwise the
        # overnight window / urgency logic applies as usual.
        grid_charging = result.battery == BAT_CHARGE and snap.scheduled_grid_charge
        result.ev_decisions = self._decide_evs(
            snap, surplus_w, grid_ok=grid_charging, use_window=True)
        # Don't empty the home battery into the car (double conversion losses,
        # and the battery plan does not count the EV as home load): while an EV
        # charges from the grid, hold the battery instead of discharging.
        ev_on_grid = any(d["decision"] == EV_CHARGE and not d["reason"].startswith("solar")
                         for d in result.ev_decisions)
        if result.battery == BAT_DISCHARGE and ev_on_grid:
            result.battery = BAT_STANDBY
            result.reason = "Plan: discharge, but an EV is charging from the grid — hold battery"

    def _decide_eco(self, snap, surplus_w, result):
        if snap.battery_soc_pct < snap.battery_min_soc:
            result.battery = BAT_CHARGE
            result.ev_decisions = self._all_evs_pause(snap)
            result.reason = "ECO: battery below min SOC"
            return

        if surplus_w > 200 and snap.battery_soc_pct < snap.battery_max_soc:
            result.battery = BAT_CHARGE
            result.ev_decisions = self._decide_evs(snap, surplus_w)
            result.reason = f"ECO: solar surplus {surplus_w:.0f}W"
            return

        if snap.battery_soc_pct > snap.battery_min_soc and snap.grid_power_w > 200:
            result.battery = BAT_DISCHARGE
            result.ev_decisions = self._all_evs_pause(snap)
            result.reason = "ECO: grid import — discharging battery"
            return

        result.battery = BAT_IDLE
        result.ev_decisions = self._decide_evs(snap, surplus_w)
        result.reason = "ECO: balanced"

    def _decide_cheap(self, snap, surplus_w, result):
        """Grid-charge in the cheapest slots, self-consumption the rest of the time.

        The battery charges from the grid when the tariff is under the cheap
        threshold or in one of the N cheapest slots of the next 24 h. Otherwise
        it stores solar surplus and covers the house load — except in slots
        as cheap as the charging ones, where it holds its charge (spending it
        there would only buy it back at the same price, minus the losses).
        The house deficit (load − solar, not the grid meter) drives discharge,
        so covering the load does not switch the battery off again.
        """
        is_cheap   = self._update_cheap_state(snap)
        is_optimal = self._current_slot_is_optimal(snap)
        tariff = snap.tariff_eur_kwh
        lbl = f"{tariff:.3f}" if tariff is not None else "unknown"
        soc = snap.battery_soc_pct
        deficit_w = -surplus_w
        urgent = [ev for ev in snap.evs
                  if isinstance(ev, EvSnapshot) and self._ev_urgent(ev, snap.now)]

        if (is_cheap or is_optimal) and soc < snap.battery_max_soc:
            label = (f"cheapest-slot ({lbl})" if (is_optimal and not is_cheap)
                     else f"tariff {lbl}")
            result.battery = BAT_CHARGE
            result.ev_decisions = self._decide_evs(snap, grid_ok=True)
            result.reason = f"CHEAP: {label} — charging"
        elif urgent:
            result.battery = BAT_IDLE
            result.ev_decisions = self._decide_evs(snap, urgent_set=urgent)
            result.reason = f"CHEAP: EV urgent — {', '.join(ev.name for ev in urgent)}"
        elif surplus_w > 200 and soc < snap.battery_max_soc:
            result.battery = BAT_CHARGE
            result.ev_decisions = self._decide_evs(snap, surplus_w)
            result.reason = f"CHEAP: solar surplus {surplus_w:.0f}W"
        elif deficit_w > 200 and soc > snap.battery_min_soc:
            result.ev_decisions = self._all_evs_pause(snap)
            if self._as_cheap_as_charging(snap):
                result.battery = BAT_STANDBY
                result.reason = f"CHEAP: tariff {lbl} as low as the charging slots — hold battery"
            else:
                result.battery = BAT_DISCHARGE
                result.reason = f"CHEAP: battery covers home load (tariff {lbl})"
        else:
            result.battery = BAT_IDLE
            result.ev_decisions = self._decide_evs(snap, surplus_w)
            if deficit_w > 200:
                result.reason = "CHEAP: battery at minimum SOC"
            elif surplus_w > 200:
                result.reason = "CHEAP: battery full"
            else:
                result.reason = "CHEAP: balanced"

    # ── EV decision helper ────────────────────────────────────────────────────

    def _decide_evs(self, snap, surplus_w: float = 0.0, grid_ok: bool = False,
                    use_window: bool = False,
                    urgent_set: Optional[list] = None) -> list:
        """Charge / pause each EV.

        Priority: urgency (departure) > EV plan (cheapest slots before
        departure) > grid charging allowed by the caller > solar surplus
        (only when it can feed the charger's minimum power, with hysteresis)
        > legacy overnight window (only when there is no EV plan).
        Then a minimum dwell time stops the charger from toggling every cycle.
        """
        urgent_set = urgent_set or []
        decisions = []
        for ev in snap.evs:
            if not isinstance(ev, EvSnapshot):
                continue
            charging_now = ev.switch_on
            if not ev.connected:
                dec, why = EV_PAUSE, "not plugged in"
            elif not self._ev_needs_charge(ev):
                dec, why = EV_PAUSE, "target SOC reached"
            elif ev in urgent_set:
                dec, why = EV_CHARGE, "urgent before departure"
            elif ev.planned_charge:
                dec, why = EV_CHARGE, "planned cheap slot"
            elif grid_ok:
                dec, why = EV_CHARGE, "cheap grid"
            elif surplus_w >= ev.min_charge_w * (EV_SOLAR_KEEP_RATIO if charging_now else 1.0):
                dec, why = EV_CHARGE, f"solar surplus {surplus_w:.0f}W"
            elif (ev.planned_charge is None and use_window
                  and self._within_ev_window(ev, snap.now)):
                dec, why = EV_CHARGE, "overnight window (no price plan)"
            else:
                dec = EV_PAUSE
                why = ("waiting for a cheaper slot" if ev.planned_charge is False
                       else "no surplus / not a cheap slot")
            dec, why = self._dwell(ev, dec, why, snap.now, ev in urgent_set)
            decisions.append({
                "name": ev.name,
                "charger_switch": ev.charger_switch,
                "decision": dec,
                "reason": why,
            })
        return decisions

    def _dwell(self, ev, dec, why, now, urgent):
        """Keep a decision for at least EV_MIN_DWELL_S (chargers and cars dislike
        rapid start/stop). Urgency and 'target reached' bypass it."""
        prev = self._ev_last.get(ev.name)
        if prev and prev[0] != dec and not urgent and why != "target SOC reached" \
                and why != "not plugged in" \
                and (now - prev[1]).total_seconds() < EV_MIN_DWELL_S:
            return prev[0], prev[2] + " (holding)"
        if not prev or prev[0] != dec:
            self._ev_last[ev.name] = (dec, now, why)
        return dec, why

    def _all_evs_pause(self, snap, why: str = "paused") -> list:
        out = []
        for ev in snap.evs:
            if not isinstance(ev, EvSnapshot):
                continue
            # Never interrupt an urgent charge.
            if ev.connected and self._ev_needs_charge(ev) and self._ev_urgent(ev, snap.now):
                out.append({"name": ev.name, "charger_switch": ev.charger_switch,
                            "decision": EV_CHARGE, "reason": "urgent before departure"})
            else:
                out.append({"name": ev.name, "charger_switch": ev.charger_switch,
                            "decision": EV_PAUSE, "reason": why})
        return out

    # ── Static helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _compute_net(snap):
        """Grid power and solar surplus *excluding* the EVs' own consumption.

        The house sensor usually includes the EV charger: without removing it,
        an EV started on surplus would wipe the surplus out and be stopped at
        the next cycle (on/off flapping).
        """
        house = snap.house_power_w
        if house is None:
            house = snap.solar_power_w + snap.grid_power_w
        house -= ev_load_w(snap.evs, house)
        surplus = snap.solar_power_w - house
        return snap.grid_power_w, surplus

    @staticmethod
    def _ev_needs_charge(ev: EvSnapshot) -> bool:
        if ev.soc_pct is not None:
            return ev.soc_pct < ev.target_soc
        return ev.connected

    @staticmethod
    def _within_ev_window(ev: EvSnapshot, now: datetime) -> bool:
        try:
            dep_h, dep_m = map(int, ev.departure_time.split(":"))
            departure = now.replace(hour=dep_h, minute=dep_m, second=0, microsecond=0)
            window_start = departure.replace(hour=21, minute=0)
            if window_start > departure:
                window_start -= timedelta(days=1)
            return window_start <= now <= departure
        except (ValueError, AttributeError):
            return False
