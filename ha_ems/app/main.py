"""
HA EMS Add-on -- FastAPI application.
"""
from __future__ import annotations

import asyncio

import httpx
import json
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from . import ha_client, settings as settings_module
from .energy_html import ENERGY_HTML
from .energy_log import EnergyLogger
from .epex import fetch_prices, resolve_zone
from .optimizer import (EV_PRESENT_W, EmsDecision, EmsOptimizer, EmsSnapshot, EvSnapshot,
                        ems_controls_switches, ev_load_w)
from .forecast import (fetch_solar_forecast, ConsumptionHistory, SolarCalibration, is_daylight,
                       solar_window, hourly_means_from_history)
from .scheduler import build_schedule, current_scheduled_action, plan_ev_charging, plan_summary
from .settings import EmsSettings
from .solis import KeepAlive

logging.basicConfig(level=logging.INFO)
_LOGGER = logging.getLogger(__name__)

_settings: EmsSettings = settings_module.load()
_optimizer = EmsOptimizer()
_rc_keepalive = KeepAlive()
_last_state: dict = {}
_loop_task: Optional[asyncio.Task] = None
_epex_data: dict = {}
_epex_task: Optional[asyncio.Task] = None
_solar_forecast: dict = {}
_solar_fetched_at: Optional[datetime] = None
_schedule: list = []
_schedule_built_at: Optional[str] = None

# Forecast.Solar free tier is limited to ~12 calls/day per lat/lon.
# We only refresh during daylight hours (no point fetching at 03:00), and
# space calls ~2 h apart to stay well within the quota while still adapting
# to rapidly changing weather.
SOLAR_REFRESH_INTERVAL = timedelta(hours=2)
_consumption_history: ConsumptionHistory = ConsumptionHistory(
    country=(_settings.epex_zone or "BE")[:2].upper())
_solar_calib: SolarCalibration = SolarCalibration()
_energy_logger: EnergyLogger = EnergyLogger()
_meter_last: dict = {}   # role -> last cumulative kWh reading (for meter deltas)
_schedule_task: Optional[asyncio.Task] = None

# All-time EPEX price extremes (per zone), so the price chart can be coloured
# against fixed historical bounds instead of each day's own min/max — a 0.05 €
# slot then looks the same green whatever the rest of that particular day was.
EPEX_EXTREMES_PATH = "/data/epex_extremes.json"
_epex_extremes: dict = {}   # zone -> {"min": float, "max": float}


def _load_epex_extremes() -> None:
    global _epex_extremes
    try:
        if os.path.exists(EPEX_EXTREMES_PATH):
            with open(EPEX_EXTREMES_PATH) as f:
                _epex_extremes = json.load(f)
    except Exception as exc:
        _LOGGER.error("Failed to load EPEX extremes: %s", exc)
        _epex_extremes = {}


def _update_epex_extremes(zone: str, data: dict) -> None:
    """Widen the stored min/max for `zone` with the freshly fetched prices."""
    slots = (data.get("prices_today") or []) + (data.get("prices_tomorrow") or [])
    vals = [s["price_eur_kwh"] for s in slots if s.get("price_eur_kwh") is not None]
    if not vals:
        return
    cur = _epex_extremes.get(zone) or {}
    lo = min([cur["min"]] + vals) if "min" in cur else min(vals)
    hi = max([cur["max"]] + vals) if "max" in cur else max(vals)
    if cur.get("min") == lo and cur.get("max") == hi:
        return
    _epex_extremes[zone] = {"min": round(lo, 6), "max": round(hi, 6)}
    try:
        with open(EPEX_EXTREMES_PATH, "w") as f:
            json.dump(_epex_extremes, f)
    except Exception as exc:
        _LOGGER.error("Failed to save EPEX extremes: %s", exc)


_load_epex_extremes()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loop_task, _epex_task, _schedule_task
    settings_module.save_runtime(_settings)
    _LOGGER.info("Settings persisted to disk on startup")
    _loop_task = asyncio.create_task(ems_loop())
    _LOGGER.info("EMS optimizer loop started")
    if _settings.epex_token:
        _epex_task = asyncio.create_task(epex_loop())
        _LOGGER.info("EPEX price loop started (zone %s)", _settings.epex_zone)
    _schedule_task = asyncio.create_task(schedule_loop())
    _LOGGER.info("24h schedule loop started")
    yield
    if _loop_task:
        _loop_task.cancel()
    if _epex_task:
        _epex_task.cancel()
    if _schedule_task:
        _schedule_task.cancel()
    # Flush state to disk so nothing is lost on shutdown/restart
    try:
        _consumption_history.save()
        _solar_calib.save()
        _energy_logger.flush()
    except Exception as exc:
        _LOGGER.error("Shutdown flush error: %s", exc)
    _LOGGER.info("EMS loops stopped")


app = FastAPI(title="HA EMS", lifespan=lifespan)


async def ems_loop():
    while True:
        try:
            await run_optimizer()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            _LOGGER.error("Optimizer loop error: %s", exc)
        await asyncio.sleep(_settings.update_interval)


async def epex_loop():
    global _epex_data
    while True:
        try:
            data = await fetch_prices(resolve_zone(_settings.epex_zone), _settings.epex_token)
            if data:
                _epex_data = data
                _update_epex_extremes(_settings.epex_zone, data)
                await _publish_epex(data)
                _LOGGER.info("EPEX price updated: %.4f EUR/kWh (zone %s)",
                             data.get("current_price") or 0, _settings.epex_zone)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            _LOGGER.error("EPEX loop error: %s", exc)
        await asyncio.sleep(15 * 60)


async def rebuild_schedule() -> None:
    """Rebuild the 24h battery schedule from forecasts + EPEX prices."""
    global _solar_forecast, _solar_fetched_at, _schedule, _schedule_built_at
    s = _settings
    if s.panel_kwp > 0:
        now = datetime.now()
        stale = (
            _solar_fetched_at is None
            or not _solar_forecast
            or (now - _solar_fetched_at) >= SOLAR_REFRESH_INTERVAL
        )
        day = is_daylight(s.latitude, s.longitude, now, margin_h=1.0)
        if stale and (day or not _solar_forecast):
            # During the night we keep the last known forecast; we do allow one
            # fetch before sunrise (margin_h=1 h) so the first schedule of the
            # day already has fresh data, and one more just after sunset so the
            # evening slots are correctly priced.
            try:
                fc = await fetch_solar_forecast(
                    s.latitude, s.longitude, s.panel_tilt, s.panel_azimuth, s.panel_kwp
                )
                if fc:  # keep the previous forecast on empty/error (e.g. 429)
                    _solar_forecast = fc
                    _solar_fetched_at = now
                    sr, ss = solar_window(s.latitude, s.longitude, now)
                    _LOGGER.info(
                        "Solar forecast refreshed (daylight=%.1f..%.1f h, margin±1h)", sr, ss
                    )
            except Exception as exc:
                _LOGGER.error("Solar forecast error: %s", exc)
    if not _epex_data:
        _LOGGER.debug("No EPEX data — skipping schedule build")
        return
    all_epex = _epex_data.get("prices_today", []) + _epex_data.get("prices_tomorrow", [])
    if not all_epex:
        return
    buy_prices  = [{**p, "price_eur_kwh": p["price_eur_kwh"]*s.tariff_a_consumption+s.tariff_b_consumption} for p in all_epex]
    sell_prices = [{**p, "price_eur_kwh": p["price_eur_kwh"]*s.tariff_a_injection+s.tariff_b_injection} for p in all_epex]
    bat_soc = await ha_client.get_float(s.battery_soc_sensor, default=50.0) or 50.0
    lim = await refresh_battery_limits()
    # Keep _solar_forecast raw (for learning); feed the house-calibrated copy to the planner.
    calibrated_solar = _solar_calib.apply(_solar_forecast, datetime.now()) if _solar_forecast else {}
    # One-way efficiency from the user-facing round-trip figure.
    rt = min(100.0, max(50.0, float(s.battery_roundtrip_efficiency or 85))) / 100.0
    try:
        # Pure-Python DP (~0.1 s): run it off the event loop anyway.
        _schedule = await asyncio.to_thread(
            build_schedule,
            now=datetime.now(),
            solar_forecast=calibrated_solar,
            consumption_forecast=_consumption_history.forecast_next_24h(datetime.now()),
            epex_buy_prices=buy_prices,
            epex_sell_prices=sell_prices,
            battery_soc_pct=bat_soc,
            battery_capacity_kwh=s.battery_capacity_kwh,
            battery_min_soc=lim["min_soc"],
            battery_max_soc=lim["max_soc"],
            battery_max_charge_kw=lim["max_charge_w"] / 1000,
            battery_max_discharge_kw=lim["max_discharge_w"] / 1000,
            efficiency=rt ** 0.5,
            cycle_cost_eur_kwh=float(s.battery_cycle_cost or 0.0),
            allow_battery_export=bool(s.allow_battery_export),
        )
        _schedule_built_at = datetime.now().isoformat()
        _schedule_limits.clear()
        _schedule_limits.update(lim)
        _LOGGER.info("24h schedule built: %d slots", len(_schedule))
    except Exception as exc:
        _LOGGER.error("Schedule build error: %s", exc)


_battery_limits: dict = {}        # effective limits, refreshed every cycle
_schedule_limits: dict = {}       # limits the current plan was built with


async def _read_limit(entity_id: str, kind: str, voltage: float):
    """Read one battery limit from an entity; None when unusable.

    kind "power" → W (W, kW, or A × nominal voltage); kind "soc" → %.
    """
    if not entity_id:
        return None
    data = await ha_client.get_state(entity_id)
    if not data:
        return None
    try:
        val = float(data.get("state"))
    except (TypeError, ValueError):
        return None
    unit = ((data.get("attributes") or {}).get("unit_of_measurement") or "").strip()
    if kind == "power":
        if unit == "kW":
            val *= 1000.0
        elif unit == "A":
            val *= voltage
        return val if 0 < val <= 100_000 else None
    return val if 0 <= val <= 100 else None


async def refresh_battery_limits() -> dict:
    """Effective battery limits: linked entity if set and valid, else the
    fixed value from the settings."""
    global _battery_limits
    s = _settings
    v = float(s.battery_nominal_voltage or 51.2)
    out = {}
    for key, ent, kind, fixed in (
        ("max_charge_w",    s.battery_max_charge_entity,    "power", s.battery_max_charge_w),
        ("max_discharge_w", s.battery_max_discharge_entity, "power", s.battery_max_discharge_w),
        ("min_soc",         s.battery_min_soc_entity,       "soc",   s.battery_min_soc),
        ("max_soc",         s.battery_max_soc_entity,       "soc",   s.battery_max_soc),
    ):
        val = await _read_limit(ent, kind, v)
        if ent and val is None:
            _LOGGER.warning("Battery %s: %s unavailable — using fixed %s", key, ent, fixed)
        out[key] = round(val, 1) if val is not None else float(fixed)
        out[key + "_source"] = ent if val is not None else "fixed"
    if out["min_soc"] >= out["max_soc"]:
        _LOGGER.warning("Battery SOC range %s–%s%% invalid — using fixed %s–%s%%",
                        out["min_soc"], out["max_soc"], s.battery_min_soc, s.battery_max_soc)
        out["min_soc"], out["max_soc"] = float(s.battery_min_soc), float(s.battery_max_soc)
        out["min_soc_source"] = out["max_soc_source"] = "fixed"
    _battery_limits = out
    return out


def _limits_changed(a: dict, b: dict) -> bool:
    keys = ("max_charge_w", "max_discharge_w", "min_soc", "max_soc")
    if not a or not b:
        return bool(a) != bool(b)
    return any(abs(a[k] - b[k]) > (50 if k.endswith("_w") else 0.5) for k in keys)


async def backfill_consumption(days: int = 400) -> None:
    """Import past house consumption from HA's recorder.

    1. Long-term statistics (hourly means, kept forever by HA for sensors with
       a state_class): up to ~13 months, so the forecast knows last year's
       season and public holidays from the very first run.
    2. Short-term state history (~10 days by default) for sensors without
       statistics, or hours the statistics do not cover yet.
    Hours already recorded live are never overwritten.
    """
    sensor = _settings.house_power_sensor
    if not sensor:
        return
    now = datetime.now().astimezone()
    from_stats = 0
    t = now - timedelta(days=days)
    while t < now:                      # 90-day chunks keep responses small
        t_end = min(t + timedelta(days=90), now)
        for hour_utc, watts in await ha_client.get_hourly_statistics(sensor, t, t_end):
            local = hour_utc.astimezone().replace(tzinfo=None)
            if _consumption_history.record_hour_mean(local, watts):
                from_stats += 1
        t = t_end

    from_states = 0
    unit_factor = 1.0
    for d in range(10, 0, -1):
        start = (now - timedelta(days=d)).replace(minute=0, second=0, microsecond=0)
        end = min(start + timedelta(days=1), now)
        states = await ha_client.get_history(sensor, start, end)
        if not states:
            continue
        uom = ((states[0].get("attributes") or {}).get("unit_of_measurement") or "")
        if uom:
            unit_factor = 1000.0 if uom == "kW" else 1.0
        for hour, watts in hourly_means_from_history(
                states, end.replace(tzinfo=None), unit_factor).items():
            if _consumption_history.record_hour_mean(hour, watts):
                from_states += 1
    if from_stats or from_states:
        _consumption_history.save()
    _LOGGER.info(
        "Consumption history: imported %d h from long-term statistics, %d h from "
        "state history (%d days on record)",
        from_stats, from_states, _consumption_history.days_recorded)


async def schedule_loop():
    """Rebuild the 24h schedule every 15 minutes (one EPEX slot).

    Receding horizon: each rebuild starts from the real SOC, so forecast
    errors are corrected at the next slot."""
    try:
        await backfill_consumption()
    except Exception as exc:
        _LOGGER.error("Consumption backfill error: %s", exc)
    await asyncio.sleep(15)  # brief startup delay for EPEX data
    tuned_on = None
    while True:
        try:
            # Once a day (and at start-up), re-tune the consumption forecast on
            # this house's own history: it keeps improving as data accumulates.
            if tuned_on != datetime.now().date():
                await asyncio.to_thread(_consumption_history.tune)
                tuned_on = datetime.now().date()
            await rebuild_schedule()
            _consumption_history.save()  # persist rolling history each cycle
            _solar_calib.save()          # persist learned solar correction factors
            _energy_logger.flush()       # ensure energy log is on disk
        except asyncio.CancelledError:
            break
        except Exception as exc:
            _LOGGER.error("Schedule loop error: %s", exc)
        await asyncio.sleep(15 * 60)


async def _publish_epex(data: dict) -> None:
    def _fmt(v):
        return str(round(v, 4)) if v is not None else "unavailable"

    sensors = {
        "sensor.ha_ems_epex_current_price":   (data.get("current_price"),   "EPEX Current Price",   "EUR/kWh"),
        "sensor.ha_ems_epex_next_slot_price":  (data.get("next_slot_price"), "EPEX Next Slot Price", "EUR/kWh"),
        "sensor.ha_ems_epex_today_min":        (data.get("today_min"),       "EPEX Today Min",       "EUR/kWh"),
        "sensor.ha_ems_epex_today_max":        (data.get("today_max"),       "EPEX Today Max",       "EUR/kWh"),
        "sensor.ha_ems_epex_today_avg":        (data.get("today_avg"),       "EPEX Today Avg",       "EUR/kWh"),
        "sensor.ha_ems_epex_tomorrow_min":     (data.get("tomorrow_min"),    "EPEX Tomorrow Min",    "EUR/kWh"),
        "sensor.ha_ems_epex_tomorrow_max":     (data.get("tomorrow_max"),    "EPEX Tomorrow Max",    "EUR/kWh"),
    }
    for entity_id, (value, name, unit) in sensors.items():
        await ha_client.set_entity_state(entity_id, _fmt(value),
            {"friendly_name": name, "unit_of_measurement": unit,
             "icon": "mdi:currency-eur", "device_class": "monetary", "state_class": "measurement"})
    if data.get("prices_today"):
        await ha_client.set_entity_state(
            "sensor.ha_ems_epex_current_price", _fmt(data.get("current_price")),
            {"friendly_name": "EPEX Current Price", "unit_of_measurement": "EUR/kWh",
             "icon": "mdi:currency-eur", "device_class": "monetary", "state_class": "measurement",
             "zone": _settings.epex_zone, "slot_minutes": data.get("slot_minutes"),
             "today_min": data.get("today_min"), "today_max": data.get("today_max"),
             "today_avg": data.get("today_avg"), "tomorrow_min": data.get("tomorrow_min"),
             "tomorrow_max": data.get("tomorrow_max"),
             "prices_today": data.get("prices_today", []),
             "prices_tomorrow": data.get("prices_tomorrow", [])})


async def _read_meter(entity_id: str):
    """Return a cumulative kWh meter reading, or None if not configured/unavailable."""
    if not entity_id:
        return None
    val = await ha_client.get_float(entity_id, default=-1.0)
    return val if val >= 0 else None


def _meter_delta(role: str, current):
    """Per-interval delta for a cumulative meter; handles first read and resets."""
    if current is None:
        return None
    last = _meter_last.get(role)
    _meter_last[role] = current
    if last is None or current < last:   # first read or counter reset
        return 0.0
    return current - last


async def _apply_battery(s: EmsSettings, action: str) -> None:
    """Drive the battery switches: release the unwanted ones, then set the wanted one.

    On some inverters these switches are views of one mode register (Solis
    43135: 0 = none, 1 = force charge, 2 = force discharge), so turning *any*
    of them off writes 0 and cancels the active mode. Hence: never switch off
    what is already off, and always send the "on" last.
    """
    switches = {"charge": s.battery_charge_switch,
                "discharge": s.battery_discharge_switch,
                "standby": s.battery_standby_switch}
    wanted = switches.get(action, "")
    for sw in switches.values():
        if not sw or sw == wanted:
            continue
        data = await ha_client.get_state(sw)
        # Unknown / unavailable: switch it off to be safe.
        if data is None or str(data.get("state", "")).lower() != "off":
            await ha_client.turn_off(sw)
    if not wanted:
        _rc_keepalive.reset()
        return
    data = await ha_client.get_state(wanted)
    already_on = str((data or {}).get("state", "")).lower() == "on"
    await ha_client.turn_on(wanted)
    if already_on:
        await _rc_keepalive.refresh(wanted, s.update_interval)
    else:
        await _rc_keepalive.started(wanted)


FORCE_MAX_MIN = 12 * 60                 # "until done" still ends one day
_switch_lock = asyncio.Lock()           # one writer at a time on the battery switches


def forced_action(s: EmsSettings) -> str:
    """Action forced from the dashboard right now: charge / discharge / car / ""."""
    try:
        if datetime.now() < datetime.fromisoformat(s.force_until):
            return s.force_action
    except (ValueError, TypeError):
        pass
    return ""


def force_finished(s: EmsSettings, bat_soc: float, lim: dict, evs: list) -> bool:
    """Should the forced action stop (time, battery limit, car done)?"""
    action = forced_action(s)
    if not action:
        return True
    if action == "charge":
        return bat_soc >= lim["max_soc"]
    if action == "discharge":
        return bat_soc <= lim["min_soc"]
    ev = next((e for e in evs if e.charger_switch == s.force_ev), None)
    return ev is None or not ev.connected or (ev.soc_pct is not None and ev.soc_pct >= ev.target_soc)


async def end_force(s: EmsSettings) -> None:
    """Forget the forced action and release the switches it turned on.

    In AUTO/ECO/CHEAP the next decision takes over (the EV charger is left to it,
    to avoid an off/on flap); in MANUAL and OFF nobody else would turn off what
    the button turned on.
    """
    async with _switch_lock:
        if not s.force_until:
            return
        action, car, started = s.force_action, s.force_ev, s.force_ev_started
        s.force_action = s.force_until = s.force_ev = ""
        s.force_ev_started = False
        settings_module.save_runtime(s)
        sw = {"charge": s.battery_charge_switch,
              "discharge": s.battery_discharge_switch}.get(action)
        if sw:
            _rc_keepalive.reset()
            await ha_client.turn_off(sw)
        if car and started and not ems_controls_switches(s.mode):
            await ha_client.turn_off(car)


async def apply_decision(s: EmsSettings, decision: EmsDecision, ev_snapshots: list,
                         decided_mode: str, forced: str = "") -> bool:
    """Send the battery and EV charger switch commands for `decision`.

    In MANUAL and OFF the user owns the switches: nothing is sent and False is
    returned. Both the mode the decision was made in and the live mode are
    checked, so a mode change in the middle of a cycle can never let a stale
    decision overwrite what the user just set by hand.

    `forced`: the action the user asked for with a dashboard button; it is applied
    in every mode, but in MANUAL / OFF it only touches the battery ("charge",
    "discharge") or the chosen charger ("car"), nothing else.
    """
    hands_off = not (ems_controls_switches(decided_mode) and ems_controls_switches(s.mode))
    async with _switch_lock:
        if forced != forced_action(s):
            return False                    # started or stopped during this cycle
        if hands_off and forced not in ("charge", "discharge"):
            _rc_keepalive.reset()
            if not forced:
                return False
        else:
            await _apply_battery(s, decision.battery)

    # Only send a command when the switch must change: re-sending on/off every
    # cycle spams HA and some chargers/cars react badly to it.
    sw_state = {ev.charger_switch: ev.switch_on for ev in ev_snapshots}
    for ev_dec in decision.ev_decisions:
        sw = ev_dec.get("charger_switch", "")
        if not sw or (hands_off and sw != s.force_ev):
            continue
        want_on = ev_dec["decision"] == "charge" or ev_dec.get("release", False)
        if sw_state.get(sw) == want_on:
            continue
        if want_on:
            await ha_client.turn_on(sw)
        else:
            await ha_client.turn_off(sw)
    return True


def ev_decision_entity(name: str) -> str:
    safe_name = name.lower().replace(" ", "_").replace("-", "_")
    return f"sensor.ha_ems_ev_{safe_name}_decision"


def _force_car(s: EmsSettings, snap: EmsSnapshot, decision: EmsDecision, evs: list) -> None:
    """Charge the chosen car now; the battery keeps following the EMS decision."""
    ev = next(e for e in evs if e.charger_switch == s.force_ev)
    decision.ev_decisions = [
        d for d in decision.ev_decisions if d["charger_switch"] != s.force_ev
    ] + [{"name": ev.name, "charger_switch": ev.charger_switch, "decision": "charge",
          "reason": f"requested, until {s.force_until[11:16]} at the latest"}]
    if decision.battery == "discharge":
        # Same rule as for planned EV charging: don't force-empty the battery into the car.
        decision.battery = "standby"
    elif (decision.battery == "charge" and snap.battery_soc_pct >= snap.battery_min_soc
          and (snap.mode == "eco" or (snap.scheduled_battery and not snap.scheduled_grid_charge))):
        # A battery charge meant for solar only: the car now takes that solar,
        # and forcing the charge would buy from the grid instead.
        car_w = ev.power_w if ev.power_w and ev.power_w > EV_PRESENT_W else ev.max_charge_w
        if decision.solar_surplus_w - car_w <= 200:
            decision.battery = "idle"
    decision.reason = f"{ev.name} charging on request · {decision.reason}"


_ev_goal_last: dict = {}                # entity -> last valid target SOC / departure


def parse_target_soc(state: str) -> Optional[float]:
    try:
        value = float(state)
    except ValueError:
        return None
    return value if 0 < value <= 100 else None


def parse_departure(state: str) -> Optional[str]:
    """"07:30", "07:30:00" or a date and time -> local "HH:MM"."""
    try:
        if len(state) <= 8:
            return datetime.strptime(":".join(state.split(":")[:2]), "%H:%M").strftime("%H:%M")
        dt = datetime.fromisoformat(state.replace("Z", "+00:00"))
        return (dt.astimezone() if dt.tzinfo else dt).strftime("%H:%M")
    except ValueError:
        return None


async def _ev_goal(entity: str, parse, fixed):
    """Goal set in the car. While the car is unreachable its last known goal is
    kept; the fixed setting is only used when the car never gave one."""
    if not entity:
        return fixed
    value = parse(str((await ha_client.get_state(entity) or {}).get("state", "")).strip())
    if value is not None:
        _ev_goal_last[entity] = value
    return _ev_goal_last.get(entity, fixed)


async def run_optimizer():
    global _last_state
    s = _settings

    solar_w   = await ha_client.get_float(s.solar_power_sensor)
    grid_w    = await ha_client.get_float(s.grid_power_sensor)
    house_w   = await ha_client.get_float(s.house_power_sensor) if s.house_power_sensor else None
    bat_soc   = await ha_client.get_float(s.battery_soc_sensor, default=50.0)
    bat_power = await ha_client.get_float(s.battery_power_sensor) if s.battery_power_sensor else None
    tariff    = await ha_client.get_float(s.tariff_sensor) if s.tariff_sensor else None

    if _epex_data and _epex_data.get("current_price") is not None:
        tariff = _epex_data["current_price"]

    epex_raw = tariff
    if tariff is not None:
        effective_consumption = tariff * s.tariff_a_consumption + s.tariff_b_consumption
        effective_injection   = tariff * s.tariff_a_injection   + s.tariff_b_injection
    else:
        effective_consumption = None
        effective_injection   = None

    ev_snapshots: list[EvSnapshot] = []
    now_dt = datetime.now()
    for ev_cfg in s.evs:
        soc_sensor   = ev_cfg.get("soc_sensor", "")
        charger_sw   = ev_cfg.get("charger_switch", "")
        power_sensor = ev_cfg.get("power_sensor", "")
        plug_sensor  = ev_cfg.get("plug_sensor", "")
        # An unavailable SOC is unknown, never 0 % (that used to fake an
        # "urgent" charge whenever the car's cloud API was down).
        ev_soc = await ha_client.get_float(soc_sensor, default=-1.0) if soc_sensor else None
        if ev_soc is not None and ev_soc < 0:
            ev_soc = None
        ev_on  = await ha_client.get_bool(charger_sw) if charger_sw else False
        ev_pw  = await ha_client.get_float(power_sensor, default=-1.0) if power_sensor else None
        if ev_pw is not None and ev_pw < 0:
            ev_pw = None
        target = await _ev_goal(ev_cfg.get("target_soc_entity", ""), parse_target_soc,
                                float(ev_cfg.get("target_soc", 80)))
        dep    = await _ev_goal(ev_cfg.get("departure_entity", ""), parse_departure,
                                ev_cfg.get("departure_time", "07:00"))
        # Plugged in? A plug sensor is authoritative; otherwise the car is
        # plugged when it draws power, and assumed plugged when we can't tell
        # (charging an absent car only flips a switch).
        unplugged = False
        if plug_sensor:
            plug = await ha_client.get_plug(plug_sensor)
            connected = plug is True
            # Unknown state, or power still flowing: don't call it unplugged.
            unplugged = plug is False and not (ev_pw is not None and ev_pw > EV_PRESENT_W)
        elif ev_pw is not None and ev_pw > EV_PRESENT_W:
            connected = True
        else:
            connected = ev_soc is None or ev_soc < target
        cap    = float(ev_cfg.get("capacity_kwh", 40))
        max_w  = float(ev_cfg.get("max_charge_w", 7400))
        planned = None
        if connected and s.mode == "auto":
            slots = plan_ev_charging(_schedule, now_dt, ev_soc, target, cap, max_w, dep)
            if slots is not None:
                cur = current_scheduled_action(_schedule, now_dt)
                planned = bool(cur and cur.hour in slots)
        ev_snapshots.append(EvSnapshot(
            name=ev_cfg.get("name", "EV"),
            charger_switch=charger_sw,
            soc_pct=ev_soc,
            target_soc=target,
            departure_time=dep,
            max_charge_w=max_w,
            capacity_kwh=cap,
            connected=connected,
            unplugged=unplugged,
            power_w=ev_pw,
            min_charge_w=float(ev_cfg.get("min_charge_w", 1400)),
            switch_on=ev_on,
            planned_charge=planned,
        ))

    # House consumption without the EV chargers (they are planned separately;
    # leaving them in would teach the forecast fake "Tuesday 19:00" peaks).
    _eff_house = house_w - ev_load_w(ev_snapshots, house_w) if house_w is not None else None

    # ── Energy accounting (kWh): prefer real cumulative meters, fall back to
    # integrating the matching power sensor. € is always computed from EPEX. ──
    interval_s = s.update_interval

    def _wh_to_kwh(w):
        return max(0.0, w) * interval_s / 3_600_000.0 if w is not None else 0.0

    m_in  = _meter_delta("grid_in",  await _read_meter(s.grid_import_energy_sensor))
    m_out = _meter_delta("grid_out", await _read_meter(s.grid_export_energy_sensor))
    m_sol = _meter_delta("solar",    await _read_meter(s.solar_energy_sensor))
    m_hou = _meter_delta("house",    await _read_meter(s.house_energy_sensor))
    m_bc  = _meter_delta("bat_chg",  await _read_meter(s.battery_charge_energy_sensor))
    m_bd  = _meter_delta("bat_dis",  await _read_meter(s.battery_discharge_energy_sensor))

    kwh_in  = m_in  if m_in  is not None else _wh_to_kwh(grid_w if grid_w and grid_w > 0 else 0.0)
    kwh_out = m_out if m_out is not None else _wh_to_kwh(-grid_w if grid_w and grid_w < 0 else 0.0)
    kwh_sol = m_sol if m_sol is not None else _wh_to_kwh(solar_w)
    kwh_hou = m_hou if m_hou is not None else _wh_to_kwh(_eff_house)
    # Solis convention: battery power < 0 = charging, > 0 = discharging
    kwh_bc  = m_bc  if m_bc  is not None else _wh_to_kwh(-bat_power if bat_power and bat_power < 0 else 0.0)
    kwh_bd  = m_bd  if m_bd  is not None else _wh_to_kwh(bat_power if bat_power and bat_power > 0 else 0.0)

    cost    = kwh_in  * effective_consumption if effective_consumption is not None else 0.0
    revenue = kwh_out * effective_injection   if effective_injection   is not None else 0.0

    _energy_logger.record_energy({
        "kwh_in": kwh_in, "kwh_out": kwh_out, "kwh_house": kwh_hou, "kwh_solar": kwh_sol,
        "kwh_bat_charge": kwh_bc, "kwh_bat_discharge": kwh_bd,
        "cost": cost, "revenue": revenue,
    })
    if _eff_house is not None and _eff_house > 0:
        _consumption_history.record(datetime.now(), _eff_house)

    # Solar self-calibration: learn how this house's real PV compares to the
    # generic Forecast.Solar prediction for the current hour.
    if s.panel_kwp > 0 and s.solar_power_sensor:
        _now = datetime.now()
        _solar_calib.observe(_now, solar_w, _solar_forecast.get(_now.strftime("%Y-%m-%dT%H:00")))

    # Battery limits may follow inverter entities: re-plan when they change.
    lim = await refresh_battery_limits()
    if _schedule and _limits_changed(lim, _schedule_limits):
        _LOGGER.info("Battery limits changed — rebuilding the plan")
        _schedule_limits.clear()
        _schedule_limits.update(lim)   # avoid re-triggering every cycle
        asyncio.create_task(rebuild_schedule())

    # Get scheduled action for this hour from 24h plan
    _sched_slot = current_scheduled_action(_schedule, datetime.now())
    _sched_bat  = _sched_slot.battery_action if _sched_slot else None
    _sched_why  = _sched_slot.reason if _sched_slot else ""
    _sched_grid = bool(_sched_slot.grid_charge) if _sched_slot else False

    snap = EmsSnapshot(
        solar_power_w=solar_w,
        grid_power_w=grid_w,
        house_power_w=house_w,
        battery_soc_pct=bat_soc,
        battery_min_soc=lim["min_soc"],
        battery_max_soc=lim["max_soc"],
        battery_max_charge_w=lim["max_charge_w"],
        battery_max_discharge_w=lim["max_discharge_w"],
        evs=ev_snapshots,
        tariff_eur_kwh=effective_consumption,
        cheap_threshold=s.cheap_threshold,
        expensive_threshold=s.expensive_threshold,
        cheap_hysteresis=s.cheap_hysteresis,
        expensive_hysteresis=s.expensive_hysteresis,
        cheap_lookahead_slots=s.cheap_lookahead_slots,
        epex_prices_today=_epex_data.get("prices_today", []) if _epex_data else [],
        mode=s.mode,
        now=datetime.now(),
        scheduled_battery=_sched_bat if s.mode == "auto" else None,
        scheduled_reason=_sched_why,
        scheduled_grid_charge=_sched_grid,
    )

    decision = _optimizer.decide(snap)
    if s.force_until and force_finished(s, bat_soc, lim, ev_snapshots):
        await end_force(s)
    forced = forced_action(s)
    if forced in ("charge", "discharge"):
        decision.battery = forced
        decision.reason = f"Forced {forced} until {s.force_until[11:16]}"
    elif forced == "car":
        _force_car(s, snap, decision, ev_snapshots)
    bat = decision.battery
    await apply_decision(s, decision, ev_snapshots, snap.mode, forced)

    await ha_client.set_entity_state("sensor.ha_ems_mode", s.mode,
        {"friendly_name": "EMS Mode", "icon": "mdi:tune"})
    await ha_client.set_entity_state("sensor.ha_ems_battery_decision", bat,
        {"friendly_name": "EMS Battery Decision", "icon": "mdi:battery-charging"})
    await ha_client.set_entity_state("sensor.ha_ems_solar_surplus", str(round(decision.solar_surplus_w)),
        {"friendly_name": "EMS Solar Surplus", "unit_of_measurement": "W", "icon": "mdi:solar-power"})
    await ha_client.set_entity_state("sensor.ha_ems_reason", decision.reason,
        {"friendly_name": "EMS Last Reason"})

    ev_pairs = [(e, d) for e in ev_snapshots for d in decision.ev_decisions
                if (d["name"], d["charger_switch"]) == (e.name, e.charger_switch)]
    for ev_snap, ev_dec in ev_pairs:
        await ha_client.set_entity_state(
            ev_decision_entity(ev_snap.name), ev_dec["decision"],
            {"friendly_name": f"EMS {ev_snap.name} Decision", "icon": "mdi:car-electric",
             "reason": ev_dec.get("reason", "")})

    ev_state_list = []
    for ev_snap, ev_dec in ev_pairs:
        ev_state_list.append({
            "name": ev_snap.name,
            "decision": ev_dec["decision"],
            "soc": round(ev_snap.soc_pct) if ev_snap.soc_pct is not None else None,
            "connected": ev_snap.connected,
            "target_soc": round(ev_snap.target_soc),
            "departure": ev_snap.departure_time,
            "power_w": round(ev_snap.power_w) if ev_snap.power_w is not None else None,
            "reason": ev_dec.get("reason", ""),
        })

    _last_state = {
        "mode": s.mode,
        "battery": bat,
        "evs": ev_state_list,
        "solar_surplus_w": round(decision.solar_surplus_w),
        "net_power_w": round(decision.net_power_w),
        "solar_w": round(solar_w),
        "grid_w": round(grid_w),
        "battery_soc": round(bat_soc),
        "tariff": round(effective_consumption, 4) if effective_consumption is not None else None,
        "tariff_injection": round(effective_injection, 4) if effective_injection is not None else None,
        "epex_raw": round(epex_raw, 4) if epex_raw is not None else None,
        "battery_w": round(bat_power) if bat_power is not None else None,
        "house_w": round(house_w) if house_w is not None else None,
        "epex_price": _epex_data.get("current_price") if _epex_data else None,
        "reason": decision.reason,
        "updated_at": datetime.now().isoformat(),
    }
    _LOGGER.info("EMS: %s", decision.reason)


def history_entities(s: EmsSettings) -> dict:
    """HA entity behind each figure of the dashboard (click → HA history)."""
    out = {
        "solar": s.solar_power_sensor,
        "grid": s.grid_power_sensor,
        "house": s.house_power_sensor,
        "surplus": "sensor.ha_ems_solar_surplus",
        "bat_soc": s.battery_soc_sensor,
        "bat_power": s.battery_power_sensor,
        "bat_decision": "sensor.ha_ems_battery_decision",
        "reason": "sensor.ha_ems_reason",
        "tariff": s.tariff_sensor,
        "kwh_in": s.grid_import_energy_sensor,
        "kwh_out": s.grid_export_energy_sensor,
        "kwh_house": s.house_energy_sensor,
        "kwh_solar": s.solar_energy_sensor,
        "kwh_charge": s.battery_charge_energy_sensor,
        "kwh_discharge": s.battery_discharge_energy_sensor,
    }
    for i, ev in enumerate(s.evs):
        out[f"ev{i}_soc"] = ev.get("soc_sensor", "")
        out[f"ev{i}_decision"] = ev_decision_entity(ev.get("name", "EV"))
    return {k: v for k, v in out.items() if v}


@app.get("/api/state")
async def api_state():
    return JSONResponse({**_last_state, "entities": history_entities(_settings),
                         "force": forced_action(_settings) or None,
                         "force_until": _settings.force_until,
                         "force_evs": [{"id": i, "name": ev.get("name", "EV")}
                                       for i, ev in enumerate(_settings.evs)
                                       if ev.get("charger_switch")]})


@app.get("/chart.js")
async def serve_chartjs():
    return FileResponse("/app/chart.umd.min.js", media_type="application/javascript")


@app.get("/api/epex")
async def api_epex():
    if not _epex_data:
        return JSONResponse({"error": "No EPEX data -- check token and zone in settings"})
    data = dict(_epex_data)
    data["zone"] = _settings.epex_zone  # so the dashboard can show the active zone
    ext = _epex_extremes.get(_settings.epex_zone)
    if ext:
        data["hist_min"] = ext.get("min")
        data["hist_max"] = ext.get("max")
    return JSONResponse(data)


@app.get("/api/energy/history")
async def api_energy_history(period: str = "hourly", date: str = "",
                             start: str = "", end: str = ""):
    return JSONResponse(
        _energy_logger.get_history(period, date or None, start or None, end or None)
    )


@app.get("/api/forecast")
async def api_forecast():
    return JSONResponse({
        "schedule": [
            {
                "hour": s.hour.isoformat(),
                "end": s.end.isoformat(),
                "minutes": s.minutes,
                "hour_label": s.hour.strftime("%H:%M"),
                "solar_w": round(s.solar_forecast_w),
                "consumption_w": round(s.consumption_forecast_w),
                "buy_price": round(s.epex_buy_price, 4) if s.epex_buy_price is not None else None,
                "sell_price": round(s.epex_sell_price, 4) if s.epex_sell_price is not None else None,
                "battery_action": s.battery_action,
                "battery_kw": s.battery_kw,
                "grid_charge": s.grid_charge,
                "soc_end_pct": s.soc_end_pct,
                "grid_kw": s.grid_kw,
                "cost_eur": s.cost_eur,
                "reason": s.reason,
            }
            for s in _schedule
        ],
        "summary": plan_summary(_schedule),
        "built_at": _schedule_built_at,
        "has_solar_forecast": bool(_solar_forecast),
        "has_history": _consumption_history.has_enough_data,
        "history_days": _consumption_history.days_recorded,
        "consumption_accuracy": _consumption_history.accuracy,
        "solar_calibration": {
            "mean_factor": _solar_calib.mean_factor,
            "hours_learned": _solar_calib.hours_learned,
            "cells_learned": _solar_calib.cells_learned,
            "today_factor": _solar_calib.today_factor,
        },
    })


@app.get("/api/power_history")
async def api_power_history():
    now_local = datetime.now()
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    roles = {
        "solar":   _settings.solar_power_sensor,
        "grid":    _settings.grid_power_sensor,
        "battery": _settings.battery_power_sensor,
        "house":   _settings.house_power_sensor,
    }
    id_to_role = {v: k for k, v in roles.items() if v}
    sensors = list(id_to_role.keys())
    if not sensors:
        return JSONResponse({"series": {}})

    url = f"{ha_client.HA_API}/history/period/{start.isoformat()}"
    params = {"filter_entity_id": ",".join(sensors), "minimal_response": "true",
              "significant_changes_only": "false"}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(url, headers=ha_client._headers(), params=params)
            if r.status_code != 200:
                return JSONResponse({"series": {}})
            data = r.json()
    except Exception as exc:
        _LOGGER.error("power_history error: %s", exc)
        return JSONResponse({"series": {}})

    series: dict[str, list] = {}
    for entity_history in data:
        if not entity_history:
            continue
        entity_id = entity_history[0].get("entity_id", "")
        role = id_to_role.get(entity_id)
        if not role:
            continue
        points = []
        for state in entity_history:
            raw = state.get("state") or state.get("s", "")
            ts  = state.get("last_changed") or state.get("lc") or state.get("lu") or ""
            try:
                val = float(raw)
                if isinstance(ts, (int, float)):
                    ts = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                points.append([ts, round(val, 1)])
            except (ValueError, TypeError):
                pass
        if points:
            series[role] = points
    return JSONResponse({"series": series})


@app.get("/api/settings")
async def api_get_settings():
    return JSONResponse({**asdict(_settings), "_effective_battery": _battery_limits})


class SettingsUpdate(BaseModel):
    solar_power_sensor: Optional[str] = None
    grid_power_sensor: Optional[str] = None
    house_power_sensor: Optional[str] = None
    battery_soc_sensor: Optional[str] = None
    battery_power_sensor: Optional[str] = None
    grid_import_energy_sensor: Optional[str] = None
    grid_export_energy_sensor: Optional[str] = None
    solar_energy_sensor: Optional[str] = None
    house_energy_sensor: Optional[str] = None
    battery_charge_energy_sensor: Optional[str] = None
    battery_discharge_energy_sensor: Optional[str] = None
    battery_charge_switch: Optional[str] = None
    battery_discharge_switch: Optional[str] = None
    battery_standby_switch: Optional[str] = None
    battery_max_charge_w: Optional[int] = None
    battery_max_discharge_w: Optional[int] = None
    battery_min_soc: Optional[int] = None
    battery_max_soc: Optional[int] = None
    battery_max_charge_entity: Optional[str] = None
    battery_max_discharge_entity: Optional[str] = None
    battery_min_soc_entity: Optional[str] = None
    battery_max_soc_entity: Optional[str] = None
    battery_nominal_voltage: Optional[float] = None
    evs: Optional[list] = None
    tariff_sensor: Optional[str] = None
    tariff_a_consumption: Optional[float] = None
    tariff_b_consumption: Optional[float] = None
    tariff_a_injection: Optional[float] = None
    tariff_b_injection: Optional[float] = None
    cheap_threshold: Optional[float] = None
    expensive_threshold: Optional[float] = None
    cheap_hysteresis: Optional[float] = None
    expensive_hysteresis: Optional[float] = None
    cheap_lookahead_slots: Optional[int] = None
    update_interval: Optional[int] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    panel_kwp: Optional[float] = None
    panel_tilt: Optional[int] = None
    panel_azimuth: Optional[int] = None
    battery_capacity_kwh: Optional[float] = None
    battery_roundtrip_efficiency: Optional[float] = None
    battery_cycle_cost: Optional[float] = None
    allow_battery_export: Optional[bool] = None


@app.post("/api/settings")
async def api_update_settings(body: SettingsUpdate):
    global _settings, _loop_task, _solar_fetched_at
    data = body.model_dump(exclude_none=True)
    if "evs" in data:
        _settings.evs = data.pop("evs")
    for k, v in data.items():
        if hasattr(_settings, k):
            setattr(_settings, k, v)
    settings_module.save_runtime(_settings)
    if _loop_task and "update_interval" in data:
        _loop_task.cancel()
        _loop_task = asyncio.create_task(ems_loop())
    if any(k in data for k in ("panel_kwp","latitude","longitude","panel_tilt","panel_azimuth")):
        _solar_fetched_at = None  # invalidate cache so the rebuild refetches solar
    if "house_power_sensor" in data:
        async def _backfill_then_rebuild():
            await backfill_consumption()
            await rebuild_schedule()
        asyncio.create_task(_backfill_then_rebuild())
    if any(k in data for k in ("panel_kwp","latitude","longitude","panel_tilt","panel_azimuth",
                               "battery_capacity_kwh","battery_roundtrip_efficiency",
                               "battery_cycle_cost","allow_battery_export",
                               "battery_min_soc","battery_max_soc",
                               "battery_max_charge_w","battery_max_discharge_w",
                               "battery_max_charge_entity","battery_max_discharge_entity",
                               "battery_min_soc_entity","battery_max_soc_entity",
                               "battery_nominal_voltage",
                               "tariff_a_consumption","tariff_b_consumption",
                               "tariff_a_injection","tariff_b_injection")):
        asyncio.create_task(rebuild_schedule())
    await run_optimizer()
    return JSONResponse({"ok": True})


class ModeUpdate(BaseModel):
    mode: str


@app.post("/api/mode")
async def api_set_mode(body: ModeUpdate):
    global _settings
    valid = {"auto", "eco", "cheap", "manual", "off"}
    if body.mode not in valid:
        return JSONResponse({"error": f"Invalid mode. Use one of: {valid}"}, status_code=400)
    _settings.mode = body.mode
    settings_module.save_runtime(_settings)
    await end_force(_settings)       # picking a mode takes over from the button
    await run_optimizer()
    return JSONResponse({"ok": True, "mode": body.mode})


class ForceRequest(BaseModel):
    action: str       # charge / discharge / car / stop
    minutes: int = 60
    ev: int = 0       # "car": index in the EV list


@app.post("/api/force")
async def api_force(body: ForceRequest):
    s = _settings

    def refuse(error):
        return JSONResponse({"error": error}, status_code=400)

    if body.action == "stop":
        await end_force(s)
        await run_optimizer()
        return JSONResponse({"ok": True})
    if body.action not in ("charge", "discharge", "car") or not 1 <= body.minutes <= FORCE_MAX_MIN:
        return refuse("invalid")
    car = ""
    if body.action == "car":
        car = s.evs[body.ev].get("charger_switch", "") if 0 <= body.ev < len(s.evs) else ""
        if not car:
            return refuse("no_switch")
    else:
        charge = body.action == "charge"
        if not (s.battery_charge_switch if charge else s.battery_discharge_switch):
            return refuse("no_switch")
        lim = await refresh_battery_limits()
        soc = await ha_client.get_float(s.battery_soc_sensor, default=-1.0)
        if soc < 0:
            return refuse("no_soc")
        if charge and soc >= lim["max_soc"]:
            return refuse("battery_full")
        if not charge and soc <= lim["min_soc"]:
            return refuse("battery_empty")

    await end_force(s)
    started = bool(car) and not await ha_client.get_bool(car)
    s.force_action, s.force_ev, s.force_ev_started = body.action, car, started
    s.force_until = (datetime.now() + timedelta(minutes=body.minutes)).isoformat(timespec="seconds")
    settings_module.save_runtime(s)
    await run_optimizer()
    if car and not forced_action(s):
        return refuse("car_not_ready")      # unplugged or already at its target
    return JSONResponse({"ok": True})


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(DASHBOARD_HTML)


@app.get("/energy", response_class=HTMLResponse)
async def energy_dashboard():
    return HTMLResponse(ENERGY_HTML)


@app.get("/api/entities")
async def api_entities(device_class: str = ""):
    url = f"{ha_client.HA_API}/states"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(url, headers=ha_client._headers())
            if r.status_code != 200:
                return JSONResponse({"entities": []})
            states = r.json()
        entities = []
        for s in states:
            eid = s.get("entity_id", "")
            attrs = s.get("attributes", {})
            dc = attrs.get("device_class", "")
            if device_class and dc != device_class:
                continue
            entities.append({"entity_id": eid,
                             "friendly_name": attrs.get("friendly_name", eid),
                             "state": s.get("state", ""),
                             "device_class": dc,
                             "unit": attrs.get("unit_of_measurement", "")})
        entities.sort(key=lambda x: x["entity_id"])
        return JSONResponse({"entities": entities})
    except Exception as exc:
        _LOGGER.error("api_entities error: %s", exc)
        return JSONResponse({"entities": []})


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Home Energy Management System</title>
<script src="chart.js"></script>
<style>
  :root {
    --bg:#f3f4f6;--card:#ffffff;--border:#e5e7eb;
    --text:#111827;--muted:#6b7280;--accent:#10b981;
    --green:#10b981;--yellow:#f59e0b;--red:#ef4444;--blue:#3b82f6;
  }
  @media(prefers-color-scheme:dark){
    :root{--bg:#111827;--card:#1f2937;--border:#374151;--text:#f9fafb;--muted:#9ca3af}
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--text);font-family:system-ui,sans-serif;padding:1rem}
  nav{display:flex;justify-content:space-between;align-items:center;background:var(--card);margin:-1rem -1rem 1.25rem;padding:.4rem 1rem 0;border-bottom:1px solid var(--border)}
  .tabs{display:flex;gap:.25rem}
  .nav-btn{padding:.6rem .9rem;margin-bottom:-1px;border:none;border-bottom:2px solid transparent;background:none;color:var(--muted);cursor:pointer;font-size:.9rem;font-weight:500;border-radius:0}
  .nav-btn:hover{color:var(--text)}
  .nav-btn.active{color:var(--text);font-weight:700;border-bottom-color:var(--text)}
  .nav-settings{font-size:1.1rem;padding:.3rem .6rem;margin:0;border:1px solid var(--border)!important;border-radius:.5rem}
  .nav-settings.active{color:var(--text)}
  .page{display:none}.page.active{display:block}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:.75rem;margin-bottom:1rem}
  .card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1rem;box-shadow:0 1px 3px rgba(0,0,0,.06)}
  .has-hist{cursor:pointer}
  .card.has-hist:hover,.reason-card.has-hist:hover{border-color:var(--accent)}
  .card-label{font-size:.7rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin-bottom:.25rem}
  .card-value{font-size:1.5rem;font-weight:700}
  .card-sub{font-size:.75rem;color:var(--muted);margin-top:.25rem}
  .badge{display:inline-block;padding:.2rem .6rem;border-radius:9999px;font-size:.75rem;font-weight:600}
  .badge-green{background:#d1fae5;color:#065f46}
  .badge-yellow{background:#fef3c7;color:#92400e}
  .badge-blue{background:#dbeafe;color:#1e40af}
  .badge-gray{background:var(--border);color:var(--muted)}
  @media(prefers-color-scheme:dark){
    .badge-green{background:#064e3b;color:#10b981}
    .badge-yellow{background:#78350f;color:#f59e0b}
    .badge-blue{background:#1e3a5f;color:#3b82f6}
  }
  .mode-bar{display:flex;gap:.5rem;flex-wrap:wrap;margin-bottom:1rem}
  .mode-btn{padding:.4rem .9rem;border-radius:.5rem;border:1px solid var(--border);background:var(--card);color:var(--muted);cursor:pointer;font-size:.85rem}
  .mode-btn.active{border-color:var(--green);color:var(--green);background:#d1fae5}
  @media(prefers-color-scheme:dark){.mode-btn.active{background:#064e3b}}
  .reason-card{background:var(--card);border:1px solid var(--border);border-radius:.75rem;padding:1rem;margin-bottom:1rem}
  .reason-card p{font-size:.85rem;color:var(--muted)}
  .section-title{font-size:.8rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin-bottom:.5rem;margin-top:.75rem}
  .updated{font-size:.7rem;color:var(--border);text-align:right;margin-top:.5rem}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--green);animation:pulse 2s infinite;display:inline-block}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
  h1{font-size:1.2rem;font-weight:600;margin-bottom:1rem;display:flex;align-items:center;gap:.5rem}
  .settings-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:1rem;margin-bottom:1rem}
  .settings-group{background:var(--card);border:1px solid var(--border);border-radius:.75rem;padding:1rem}
  .sg-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:.75rem}
  .sg-head h3{font-size:.8rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
  .pencil-btn{background:none;border:1px solid var(--border);cursor:pointer;color:var(--muted);font-size:.9rem;padding:.15rem .45rem;border-radius:.35rem;line-height:1}
  .pencil-btn:hover{background:var(--border);color:var(--text)}
  .sg-row{display:flex;justify-content:space-between;align-items:center;padding:.3rem 0;border-bottom:1px solid var(--border);font-size:.8rem}
  .sg-row:last-child{border-bottom:none}
  .sg-key{color:var(--muted)}
  .sg-val{color:var(--text);font-weight:500;max-width:60%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:right}
  .sg-edit{margin-top:.5rem;padding-top:.5rem;border-top:1px solid var(--border)}
  .combo{position:relative}
  .combo-input{width:100%;background:var(--bg);border:1px solid var(--border);color:var(--text);padding:.4rem .6rem;border-radius:.4rem;font-size:.82rem}
  .combo-input:focus{outline:none;border-color:var(--accent)}
  .combo-list{position:absolute;top:100%;left:0;right:0;background:var(--card);border:1px solid var(--border);border-radius:.4rem;max-height:190px;overflow-y:auto;z-index:300;display:none;list-style:none;padding:0;margin:2px 0 0;box-shadow:0 4px 16px rgba(0,0,0,.15)}
  .combo-list li{padding:.3rem .5rem;cursor:pointer;display:flex;align-items:center;gap:.4rem;font-size:.78rem;border-bottom:1px solid var(--border)}
  .combo-list li:last-child{border-bottom:none}
  .combo-list li:hover,.combo-list li.hl{background:var(--border)}
  .cl-name{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--text)}
  .cl-unit{font-size:.64rem;padding:.1rem .3rem;border-radius:.25rem;background:var(--border);color:var(--muted);white-space:nowrap;flex-shrink:0}
  .cl-sub{font-size:.68rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block;margin-top:.1rem}
  .cl-none{color:var(--muted);font-style:italic}
  .field{margin-bottom:.6rem}
  .field label{display:block;font-size:.78rem;color:var(--muted);margin-bottom:.2rem}
  .field select,.field input{width:100%;background:var(--bg);border:1px solid var(--border);color:var(--text);padding:.4rem .6rem;border-radius:.4rem;font-size:.82rem}
  .field select:focus,.field input:focus{outline:none;border-color:var(--accent)}
  .save-btn{background:var(--accent);color:#fff;border:none;padding:.4rem 1rem;border-radius:.5rem;cursor:pointer;font-size:.82rem;font-weight:600;margin-top:.25rem}
  .save-btn:hover{opacity:.9}
  .toast{position:fixed;bottom:1rem;right:1rem;background:var(--accent);color:#fff;padding:.5rem 1rem;border-radius:.5rem;font-size:.85rem;display:none;z-index:999}
  .ha-e-wrap{position:relative;height:400px;max-width:400px;margin:0 auto .75rem}
  .ha-e-node{position:absolute;display:flex;flex-direction:column;align-items:center;gap:.25rem;z-index:1}
  .ha-e-node.solar{top:0;left:calc(50% - 40px)}
  .ha-e-node.grid{top:calc(50% - 40px);left:0}
  .ha-e-node.home{top:calc(50% - 40px);right:0}
  .ha-e-node.battery{bottom:0;left:calc(50% - 40px)}
  .ha-e-circle{width:80px;height:80px;border-radius:50%;border:2px solid var(--border);background:var(--card);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1px;font-size:.72rem;box-shadow:0 1px 4px rgba(0,0,0,.08)}
  .ha-e-circle.c-solar{border-color:#ff9800;color:#ff9800}
  .ha-e-circle.c-grid{border-color:#488fc2;color:#488fc2}
  .ha-e-circle.c-home{border-color:var(--accent);color:var(--accent);border-width:3px}
  .ha-e-circle.c-battery{border-color:#4db6ac;color:#4db6ac}
  .ha-e-val{font-size:.82rem;font-weight:700;color:var(--text)}
  .ha-e-sub{font-size:.65rem;color:var(--muted)}
  .ha-e-label{font-size:.68rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
  .ha-e-node.solar{flex-direction:column}
  .ha-e-node.solar .ha-e-label{order:-1}
  .ha-e-node.grid .ha-e-label,.ha-e-node.battery .ha-e-label{order:1}
  .ha-e-node.home{align-items:center}
  .ha-e-node.home .ha-e-label{order:1}
  .ha-e-lines{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:0;overflow:visible}
  .ha-e-path{fill:none;stroke-width:2;stroke:transparent;vector-effect:non-scaling-stroke;transition:stroke 0.4s}
  .d-solar{fill:#ff9800}.d-return{fill:#ff9800}.d-grid{fill:#488fc2}
  .d-bat-home{fill:#4db6ac}.d-bat-grid{fill:#4db6ac}
  .epex-pills{display:grid;grid-template-columns:repeat(4,1fr);gap:.5rem;margin-bottom:.75rem}
  @media(max-width:600px){.epex-pills{grid-template-columns:repeat(2,1fr)}}
  @media(max-width:600px){.epex-pills .pill-val{font-size:.8rem}}
  .pill{background:var(--bg);border:1px solid var(--border);border-radius:.5rem;padding:.4rem .6rem;text-align:center}
  .pill-label{font-size:.62rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
  .pill-val{font-size:.95rem;font-weight:700;margin-top:.1rem}
  .day-toggle{display:flex;gap:.4rem}
  .day-btn{padding:.2rem .6rem;border-radius:.4rem;border:1px solid var(--border);background:none;color:var(--muted);cursor:pointer;font-size:.75rem}
  .day-btn.active{background:var(--accent);border-color:var(--accent);color:#fff}
  .hist-nav{display:flex;align-items:center;gap:.4rem}
  .hist-date{background:var(--bg);border:1px solid var(--border);color:var(--text);padding:.3rem .5rem;border-radius:.4rem;font-size:.8rem}
  /* HA-style energy period selector */
  .ha-period{display:flex;align-items:center;gap:.4rem;background:var(--card);border:1px solid var(--border);border-radius:.7rem;padding:.3rem .45rem}
  .ha-period-label{min-width:5.5rem;text-align:center;font-weight:600;font-size:.92rem;color:var(--text);white-space:nowrap}
  .ha-icon-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;width:34px;height:34px;border:none;background:none;color:var(--accent);cursor:pointer;border-radius:50%;flex:none}
  .ha-icon-btn:hover{background:rgba(127,127,127,.14)}
  .ha-icon-btn svg{width:22px;height:22px;fill:currentColor;pointer-events:none}
  .ha-icon-btn input[type=date]{position:absolute;inset:0;width:100%;height:100%;opacity:0;border:none;cursor:pointer;padding:0}
  .ha-now-btn{padding:.25rem .75rem;border-radius:1rem;border:1px solid var(--accent);background:var(--accent);color:#fff;cursor:pointer;font-size:.78rem;font-weight:600}
  .ha-now-btn:hover{filter:brightness(1.08)}
  /* HA-style period bar + calendar popover */
  .hist-bar{display:flex;align-items:center;justify-content:center;gap:.3rem;background:var(--card);border:1px solid var(--border);border-radius:1.4rem;padding:.25rem .5rem;margin:.75rem auto;width:max-content;max-width:100%;box-shadow:0 1px 3px rgba(0,0,0,.08)}
  .hist-range-label{min-width:8rem;text-align:center;font-weight:600;font-size:.95rem;color:var(--text);cursor:pointer;padding:0 .4rem;white-space:nowrap}
  .hist-overlay{position:fixed;inset:0;background:rgba(0,0,0,.4);display:none;align-items:center;justify-content:center;z-index:1000}
  .hist-overlay.open{display:flex}
  .hist-pop{display:flex;background:var(--card);color:var(--text);border-radius:.9rem;overflow:hidden;box-shadow:0 12px 40px rgba(0,0,0,.3);max-width:95vw;max-height:92vh}
  .hist-presets{display:flex;flex-direction:column;padding:.5rem;border-right:1px solid var(--border);min-width:11rem;overflow:auto}
  .hist-preset{text-align:left;background:none;border:none;color:var(--text);padding:.5rem .75rem;border-radius:.5rem;cursor:pointer;font-size:.9rem;white-space:nowrap}
  .hist-preset:hover{background:rgba(127,127,127,.14)}
  .hist-preset.active{background:var(--accent);color:#fff}
  .hist-cal{padding:.75rem;min-width:18rem}
  .cal-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:.5rem}
  .cal-title{font-weight:600;font-size:.95rem;text-transform:capitalize}
  .cal-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:2px}
  .cal-dow{text-align:center;font-size:.7rem;color:var(--muted);padding:.25rem 0;font-weight:600}
  .cal-day{display:flex;align-items:center;justify-content:center;height:36px;border:none;background:none;color:var(--text);cursor:pointer;font-size:.85rem;border-radius:50%}
  .cal-day:hover{background:rgba(127,127,127,.16)}
  .cal-day.muted{color:var(--muted);opacity:.45}
  .cal-day.in-range{background:rgba(16,185,129,.18);border-radius:0}
  .cal-day.range-start{background:var(--accent);color:#fff;border-radius:50% 0 0 50%}
  .cal-day.range-end{background:var(--accent);color:#fff;border-radius:0 50% 50% 0}
  .cal-day.single{background:var(--accent);color:#fff;border-radius:50%}
  .cal-actions{display:flex;justify-content:flex-end;gap:.5rem;margin-top:.75rem}
  .cal-btn-text{background:none;border:none;color:var(--accent);font-weight:600;padding:.4rem .8rem;cursor:pointer;font-size:.9rem}
  .cal-btn-primary{background:var(--accent);border:none;color:#fff;font-weight:600;padding:.4rem 1.1rem;border-radius:1rem;cursor:pointer;font-size:.9rem}
  @media(max-width:560px){.hist-pop{flex-direction:column}.hist-presets{flex-direction:row;flex-wrap:wrap;border-right:none;border-bottom:1px solid var(--border);min-width:0}}
  .chart-wrap{position:relative;height:160px;margin-bottom:.5rem}
  .price-table{width:100%;border-collapse:collapse;font-size:.75rem}
  .price-table th{color:var(--muted);font-size:.62rem;text-transform:uppercase;padding:.25rem .4rem;border-bottom:1px solid var(--border);text-align:left;position:sticky;top:0;background:var(--card)}
  .price-table td{padding:.25rem .4rem;border-bottom:1px solid var(--border)}
  .price-table tr.cur td{background:#d1fae5;color:#065f46;font-weight:700}
  @media(prefers-color-scheme:dark){.price-table tr.cur td{background:#064e3b;color:#10b981}}
  .pbar{height:5px;border-radius:2px;margin-top:2px}
  .energy-layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,300px);gap:.75rem}
  .energy-layout > *{min-width:0;overflow:hidden}
  @media(max-width:700px){.energy-layout{grid-template-columns:1fr}}
  .dual-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.75rem;margin-bottom:.75rem}
  .dual-grid > *{min-width:0;overflow:hidden}
  @media(max-width:760px){.dual-grid{grid-template-columns:1fr}}
  .flow-chart-grid{display:grid;grid-template-columns:minmax(0,300px) minmax(0,1fr);gap:.75rem;margin-bottom:.75rem;align-items:start}
  .flow-chart-grid > *{min-width:0;overflow:hidden}
  @media(max-width:720px){.flow-chart-grid{grid-template-columns:1fr}}
  .ev-fields-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:.4rem}
  @media(max-width:600px){.ev-fields-grid{grid-template-columns:repeat(2,1fr)}}
  .no-epex{font-size:.82rem;color:var(--muted);text-align:center;padding:1.25rem 0;line-height:1.7}
  .no-epex a{color:var(--accent);text-decoration:none;font-weight:500}
  .no-epex a:hover{text-decoration:underline}
</style>
</head>
<body>
<nav>
  <div class="tabs">
    <button class="nav-btn active" data-page="live" data-i18n="tab_live" onclick="showPage('live')">Live</button>
    <button class="nav-btn" data-page="consumption" data-i18n="tab_consumption" onclick="showPage('consumption')">Consumption</button>
    <button class="nav-btn" data-page="analysis" data-i18n="tab_analysis" onclick="showPage('analysis')">Analysis</button>
  </div>
  <button class="nav-btn nav-settings" data-page="settings" id="btn-settings" onclick="showPage('settings')" title="Settings">&#x270E;</button>
</nav>

<!-- SETTINGS PAGE -->
<div id="page-settings" class="page">
  <div class="settings-grid">

    <div class="settings-group">
      <div class="sg-head"><h3>Power sensors</h3><button class="pencil-btn" onclick="toggleEdit('sg-power')" title="Edit">&#x270E;</button></div>
      <div id="sg-power-view">
        <div class="sg-row"><span class="sg-key">Solar</span><span id="v_solar_power_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Grid</span><span id="v_grid_power_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">House</span><span id="v_house_power_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Battery power</span><span id="v_battery_power_sensor" class="sg-val">&#8212;</span></div>
      </div>
      <div id="sg-power-edit" class="sg-edit" style="display:none">
        <div class="field"><label>Solar production (W)</label><div class="combo"><input class="combo-input" id="s_solar_power_sensor" placeholder="Search W sensor..." autocomplete="off"><ul class="combo-list" id="sl_solar_power_sensor"></ul></div></div>
        <div class="field"><label>Grid power (W, + = import)</label><div class="combo"><input class="combo-input" id="s_grid_power_sensor" placeholder="Search W sensor..." autocomplete="off"><ul class="combo-list" id="sl_grid_power_sensor"></ul></div></div>
        <div class="field"><label>House consumption (W, optional)</label><div class="combo"><input class="combo-input" id="s_house_power_sensor" placeholder="Search W sensor..." autocomplete="off"><ul class="combo-list" id="sl_house_power_sensor"></ul></div></div>
        <div class="field"><label>Battery power (W, + charge / - discharge)</label><div class="combo"><input class="combo-input" id="s_battery_power_sensor" placeholder="Search W sensor..." autocomplete="off"><ul class="combo-list" id="sl_battery_power_sensor"></ul></div></div>
        <button class="save-btn" onclick="saveGroup(['solar_power_sensor','grid_power_sensor','house_power_sensor','battery_power_sensor'],'sg-power')">Save</button>
      </div>
    </div>

    <div class="settings-group">
      <div class="sg-head"><h3>Energy meters (kWh)</h3><button class="pencil-btn" onclick="toggleEdit('sg-energy')" title="Edit">&#x270E;</button></div>
      <div id="sg-energy-view">
        <div class="sg-row"><span class="sg-key">Grid import</span><span id="v_grid_import_energy_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Grid export</span><span id="v_grid_export_energy_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Solar</span><span id="v_solar_energy_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">House</span><span id="v_house_energy_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Battery charge</span><span id="v_battery_charge_energy_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Battery discharge</span><span id="v_battery_discharge_energy_sensor" class="sg-val">&#8212;</span></div>
      </div>
      <div id="sg-energy-edit" class="sg-edit" style="display:none">
        <p style="font-size:.72rem;color:var(--muted);margin-bottom:.5rem">Cumulative kWh meters (total_increasing). Any left empty falls back to integrating the matching power sensor. Cost &amp; revenue in € are always computed from the EPEX tariff.</p>
        <div class="field"><label>Grid import (kWh)</label><div class="combo"><input class="combo-input" id="s_grid_import_energy_sensor" placeholder="Search kWh sensor..." autocomplete="off"><ul class="combo-list" id="sl_grid_import_energy_sensor"></ul></div></div>
        <div class="field"><label>Grid export (kWh)</label><div class="combo"><input class="combo-input" id="s_grid_export_energy_sensor" placeholder="Search kWh sensor..." autocomplete="off"><ul class="combo-list" id="sl_grid_export_energy_sensor"></ul></div></div>
        <div class="field"><label>Solar production (kWh)</label><div class="combo"><input class="combo-input" id="s_solar_energy_sensor" placeholder="Search kWh sensor..." autocomplete="off"><ul class="combo-list" id="sl_solar_energy_sensor"></ul></div></div>
        <div class="field"><label>House consumption (kWh)</label><div class="combo"><input class="combo-input" id="s_house_energy_sensor" placeholder="Search kWh sensor..." autocomplete="off"><ul class="combo-list" id="sl_house_energy_sensor"></ul></div></div>
        <div class="field"><label>Battery charge (kWh)</label><div class="combo"><input class="combo-input" id="s_battery_charge_energy_sensor" placeholder="Search kWh sensor..." autocomplete="off"><ul class="combo-list" id="sl_battery_charge_energy_sensor"></ul></div></div>
        <div class="field"><label>Battery discharge (kWh)</label><div class="combo"><input class="combo-input" id="s_battery_discharge_energy_sensor" placeholder="Search kWh sensor..." autocomplete="off"><ul class="combo-list" id="sl_battery_discharge_energy_sensor"></ul></div></div>
        <button class="save-btn" onclick="saveGroup(['grid_import_energy_sensor','grid_export_energy_sensor','solar_energy_sensor','house_energy_sensor','battery_charge_energy_sensor','battery_discharge_energy_sensor'],'sg-energy')">Save</button>
      </div>
    </div>

    <div class="settings-group">
      <div class="sg-head"><h3>Battery</h3><button class="pencil-btn" onclick="toggleEdit('sg-bat')" title="Edit">&#x270E;</button></div>
      <div id="sg-bat-view">
        <div class="sg-row"><span class="sg-key">SOC sensor</span><span id="v_battery_soc_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Charge switch</span><span id="v_battery_charge_switch" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Discharge switch</span><span id="v_battery_discharge_switch" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Max charge / discharge</span><span id="v_battery_max_charge_w" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">SOC range</span><span id="v_battery_soc_range" class="sg-val">&#8212;</span></div>
      </div>
      <div id="sg-bat-edit" class="sg-edit" style="display:none">
        <div class="field"><label>Battery SOC (%)</label><div class="combo"><input class="combo-input" id="s_battery_soc_sensor" placeholder="Search % sensor..." autocomplete="off"><ul class="combo-list" id="sl_battery_soc_sensor"></ul></div></div>
        <div class="field"><label>Charge switch</label><div class="combo"><input class="combo-input" id="s_battery_charge_switch" placeholder="Search switch..." autocomplete="off"><ul class="combo-list" id="sl_battery_charge_switch"></ul></div></div>
        <div class="field"><label>Discharge switch</label><div class="combo"><input class="combo-input" id="s_battery_discharge_switch" placeholder="Search switch..." autocomplete="off"><ul class="combo-list" id="sl_battery_discharge_switch"></ul></div></div>
        <div class="field"><label>Standby switch (optional)</label><div class="combo"><input class="combo-input" id="s_battery_standby_switch" placeholder="Search switch..." autocomplete="off"><ul class="combo-list" id="sl_battery_standby_switch"></ul></div></div>
        <div class="field"><label>Max charge (W)</label><input type="number" id="s_battery_max_charge_w" min="100" max="20000"></div>
        <div class="field"><label>↳ or follow entity (W, kW or A)</label><div class="combo"><input class="combo-input" id="s_battery_max_charge_entity" placeholder="Fixed value above — or pick an entity..." autocomplete="off"><ul class="combo-list" id="sl_battery_max_charge_entity"></ul></div></div>
        <div class="field"><label>Max discharge (W)</label><input type="number" id="s_battery_max_discharge_w" min="100" max="20000"></div>
        <div class="field"><label>↳ or follow entity (W, kW or A)</label><div class="combo"><input class="combo-input" id="s_battery_max_discharge_entity" placeholder="Fixed value above — or pick an entity..." autocomplete="off"><ul class="combo-list" id="sl_battery_max_discharge_entity"></ul></div></div>
        <div class="field"><label>Min SOC (%)</label><input type="number" id="s_battery_min_soc" min="0" max="50"></div>
        <div class="field"><label>↳ or follow entity (%)</label><div class="combo"><input class="combo-input" id="s_battery_min_soc_entity" placeholder="Fixed value above — or pick an entity..." autocomplete="off"><ul class="combo-list" id="sl_battery_min_soc_entity"></ul></div></div>
        <div class="field"><label>Max SOC (%)</label><input type="number" id="s_battery_max_soc" min="50" max="100"></div>
        <div class="field"><label>↳ or follow entity (%)</label><div class="combo"><input class="combo-input" id="s_battery_max_soc_entity" placeholder="Fixed value above — or pick an entity..." autocomplete="off"><ul class="combo-list" id="sl_battery_max_soc_entity"></ul></div></div>
        <div class="field"><label>Battery voltage (V) — only for limits in A</label><input type="number" id="s_battery_nominal_voltage" step="0.1" min="12" max="1000"></div>
        <button class="save-btn" onclick="saveGroup(['battery_soc_sensor','battery_charge_switch','battery_discharge_switch','battery_standby_switch','battery_max_charge_w','battery_max_discharge_w','battery_min_soc','battery_max_soc','battery_max_charge_entity','battery_max_discharge_entity','battery_min_soc_entity','battery_max_soc_entity','battery_nominal_voltage'],'sg-bat')">Save</button>
      </div>
    </div>

    <div class="settings-group">
      <div class="sg-head"><h3>EV Fleet</h3><button class="pencil-btn" onclick="toggleEdit('sg-ev')" title="Edit">&#x270E;</button></div>
      <div id="sg-ev-view">
        <div id="ev-fleet-view"></div>
        <div class="sg-row" id="ev-fleet-empty" style="display:none">
          <span class="sg-key" style="color:var(--muted);font-style:italic">No vehicles configured</span>
        </div>
      </div>
      <div id="sg-ev-edit" class="sg-edit" style="display:none">
        <div id="ev-fleet-edit"></div>
        <div style="display:flex;gap:.5rem;margin-top:.5rem">
          <button class="save-btn" style="background:var(--border);color:var(--text)" onclick="addEv()">+ Add vehicle</button>
          <button class="save-btn" onclick="saveEvFleet()">Save fleet</button>
        </div>
      </div>
    </div>

    <div class="settings-group">
      <div class="sg-head"><h3>Tariff &amp; optimizer</h3><button class="pencil-btn" onclick="toggleEdit('sg-tariff')" title="Edit">&#x270E;</button></div>
      <div id="sg-tariff-view">
        <div class="sg-row"><span class="sg-key">Price sensor</span><span id="v_tariff_sensor" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Cheap &lt;</span><span id="v_cheap_threshold" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Expensive &gt;</span><span id="v_expensive_threshold" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Update interval</span><span id="v_update_interval" class="sg-val">&#8212;</span></div>
        <div id="v_axb_block" style="display:none">
          <div class="sg-row"><span class="sg-key">Conso a (&#xD7;EPEX)</span><span id="v_tariff_a_consumption" class="sg-val">&#8212;</span></div>
          <div class="sg-row"><span class="sg-key">Conso b (&#8364;/kWh)</span><span id="v_tariff_b_consumption" class="sg-val">&#8212;</span></div>
          <div class="sg-row"><span class="sg-key">Inject a (&#xD7;EPEX)</span><span id="v_tariff_a_injection" class="sg-val">&#8212;</span></div>
          <div class="sg-row"><span class="sg-key">Inject b (&#8364;/kWh)</span><span id="v_tariff_b_injection" class="sg-val">&#8212;</span></div>
        </div>
        <div class="sg-row"><span class="sg-key">Hysteresis cheap/exp</span><span id="v_cheap_hysteresis" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Look-ahead slots</span><span id="v_cheap_lookahead_slots" class="sg-val">&#8212;</span></div>
      </div>
      <div id="sg-tariff-edit" class="sg-edit" style="display:none">
        <div class="field"><label>Price sensor (EUR/kWh, optional)</label><div class="combo"><input class="combo-input" id="s_tariff_sensor" placeholder="Search price sensor..." autocomplete="off"><ul class="combo-list" id="sl_tariff_sensor"></ul></div></div>
        <div class="field"><label>Cheap threshold (&#8364;/kWh)</label><input type="number" id="s_cheap_threshold" step="0.01" min="0" max="1"></div>
        <div class="field"><label>Expensive threshold (&#8364;/kWh)</label><input type="number" id="s_expensive_threshold" step="0.01" min="0" max="1"></div>
        <div class="field"><label>Update interval (s)</label><input type="number" id="s_update_interval" min="10" max="3600"></div>
        <details id="axb_details" style="margin:.5rem 0">
          <summary style="font-size:.8rem;color:var(--muted);cursor:pointer">Prix effectif = a × EPEX + b <span style="font-size:.75rem">(optionnel, défaut a=1 b=0)</span></summary>
          <div style="margin-top:.5rem">
            <div class="field"><label>Consommation a (multiplicateur EPEX)</label><input type="number" id="s_tariff_a_consumption" step="0.001" min="0" max="10"></div>
            <div class="field"><label>Consommation b (fixe, &#8364;/kWh)</label><input type="number" id="s_tariff_b_consumption" step="0.001" min="-1" max="1"></div>
            <div class="field"><label>Injection a (multiplicateur EPEX)</label><input type="number" id="s_tariff_a_injection" step="0.001" min="0" max="10"></div>
            <div class="field"><label>Injection b (fixe, &#8364;/kWh)</label><input type="number" id="s_tariff_b_injection" step="0.001" min="-1" max="1"></div>
          </div>
        </details>
        <div class="field"><label>Hystérésis cheap (&#8364;/kWh)</label><input type="number" id="s_cheap_hysteresis" step="0.001" min="0" max="0.1"></div>
        <div class="field"><label>Hystérésis expensive (&#8364;/kWh)</label><input type="number" id="s_expensive_hysteresis" step="0.001" min="0" max="0.1"></div>
        <div class="field"><label>Look-ahead slots (N meilleurs slots EPEX)</label><input type="number" id="s_cheap_lookahead_slots" min="0" max="24"></div>
        <button class="save-btn" onclick="saveGroup(['tariff_sensor','cheap_threshold','expensive_threshold','cheap_hysteresis','expensive_hysteresis','cheap_lookahead_slots','update_interval','tariff_a_consumption','tariff_b_consumption','tariff_a_injection','tariff_b_injection'],'sg-tariff')">Save</button>
      </div>
    </div>


    <!-- Forecast & Panel -->
    <div class="settings-group">
      <div class="sg-head"><h3>Forecast &amp; Panel</h3><button class="pencil-btn" onclick="toggleEdit('sg-panel')" title="Edit">&#x270E;</button></div>
      <div id="sg-panel-view">
        <div class="sg-row"><span class="sg-key">Location</span><span id="v_panel_location" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Panel</span><span id="v_panel_spec" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Battery capacity</span><span id="v_battery_capacity_kwh" class="sg-val">&#8212;</span></div>
        <div class="sg-row"><span class="sg-key">Planner</span><span id="v_planner" class="sg-val">&#8212;</span></div>
      </div>
      <div id="sg-panel-edit" class="sg-edit" style="display:none">
        <div class="field"><label>Latitude</label><input type="number" id="s_latitude" step="0.0001"></div>
        <div class="field"><label>Longitude</label><input type="number" id="s_longitude" step="0.0001"></div>
        <div class="field"><label>Panel power (kWp)</label><input type="number" id="s_panel_kwp" step="0.1" min="0"></div>
        <div class="field"><label>Panel tilt (°, 0=horiz)</label><input type="number" id="s_panel_tilt" step="1" min="0" max="90"></div>
        <div class="field"><label>Panel azimuth (° from S: 0=S -90=E 90=W)</label><input type="number" id="s_panel_azimuth" step="1" min="-180" max="180"></div>
        <div class="field"><label>Battery capacity (kWh)</label><input type="number" id="s_battery_capacity_kwh" step="0.5" min="0"></div>
        <div class="field"><label>Round-trip efficiency (%)</label><input type="number" id="s_battery_roundtrip_efficiency" step="1" min="50" max="100"></div>
        <div class="field"><label>Battery wear cost (€/kWh discharged)</label><input type="number" id="s_battery_cycle_cost" step="0.005" min="0"></div>
        <div class="field"><label>Battery may export to grid</label><select id="s_allow_battery_export"><option value="false">No — battery only covers the home</option><option value="true">Yes — sell when the price is worth it</option></select></div>
        <button class="save-btn" onclick="saveGroup(['latitude','longitude','panel_kwp','panel_tilt','panel_azimuth','battery_capacity_kwh','battery_roundtrip_efficiency','battery_cycle_cost','allow_battery_export'],'sg-panel')">Save</button>
      </div>
    </div>

  </div>
</div>

<!-- LIVE PAGE (everything in kW: mode + live readings + flow + power chart) -->
<div id="page-live" class="page active">
  <div class="section-title" data-i18n="mode">Mode</div>
  <div class="mode-bar" id="modeBar">
    <button class="mode-btn" data-mode="auto">Auto</button>
    <button class="mode-btn" data-mode="eco">Eco</button>
    <button class="mode-btn" data-mode="cheap">Cheap</button>
    <button class="mode-btn" data-mode="manual">Manual</button>
    <button class="mode-btn" data-mode="off">Off</button>
  </div>
  <div class="mode-bar" style="align-items:center">
    <span id="forceBtns" style="display:contents"></span>
    <select class="mode-btn" id="forceMin" aria-label="Duration">
      <option value="30">30 min</option><option value="60">1 h</option>
      <option value="120">2 h</option><option value="180">3 h</option>
      <option value="720" selected data-i18n="force_full">Until done</option>
    </select>
    <span id="forceMsg" style="font-size:.8rem;color:var(--muted)"></span>
  </div>
  <div class="section-title" data-i18n="live_readings">Live readings</div>
  <div class="grid">
    <div class="card" data-hist="solar"><div class="card-label">Solar</div><div class="card-value" id="solar">--</div><div class="card-sub">W production</div></div>
    <div class="card" data-hist="grid"><div class="card-label">Grid</div><div class="card-value" id="grid">--</div><div class="card-sub">W (+ import)</div></div>
    <div class="card" data-hist="surplus"><div class="card-label">Solar surplus</div><div class="card-value" id="surplus">--</div><div class="card-sub">W available</div></div>
    <div class="card" data-hist="bat_soc"><div class="card-label">Battery SOC</div><div class="card-value" id="batSoc">--</div><div class="card-sub">%</div></div>
    <div id="ev-soc-cards" style="display:contents"></div>
    <div class="card" data-hist="tariff"><div class="card-label">Buy price</div><div class="card-value" id="tariff">--</div><div class="card-sub" id="tariff-sell-sub">&#8364;/kWh</div></div>
  </div>
  <div class="section-title" data-i18n="decisions">Decisions</div>
  <div class="grid">
    <div class="card" data-hist="bat_decision"><div class="card-label">Battery</div><div id="batDecision"><span class="badge badge-gray">--</span></div></div>
    <div id="ev-decision-cards" style="display:contents"></div>
  </div>
  <div class="reason-card" data-hist="reason"><div class="card-label" data-i18n="last_reason">Last decision reason</div><p id="reason">--</p></div>
  <!-- Flow + Chart -->
  <div class="flow-chart-grid">
    <div class="card">
      <div class="card-label" style="margin-bottom:.5rem;text-align:center">Live flow</div>
      <div class="ha-e-wrap" style="height:320px">
        <div class="ha-e-node solar">
          <span class="ha-e-label">Solar</span>
          <div class="ha-e-circle c-solar" data-hist="solar">
            <svg viewBox="0 0 24 24" width="22" height="22"><path fill="#ff9800" d="M11.45,2V5.55L15,3.77L11.45,2M10.45,8L8,10.46L11.75,11.71L10.45,8M2,11.45L3.77,15L5.55,11.45H2M10,2H2V10C2.57,10.17 3.17,10.25 3.77,10.25C7.35,10.26 10.26,7.35 10.27,3.75C10.26,3.16 10.17,2.57 10,2M17,22V16H14L19,7V13H22L17,22Z"/></svg>
            <span class="ha-e-val" id="ev-solar">-- W</span>
          </div>
        </div>
        <div class="ha-e-node grid">
          <div class="ha-e-circle c-grid" data-hist="grid">
            <svg viewBox="0 0 24 24" width="22" height="22"><path fill="#488fc2" d="M8.28,5.45L6.5,4.55L7.76,2H16.23L17.5,4.55L15.72,5.44L15,4H9L8.28,5.45M18.62,8H14.09L13.3,5H10.7L9.91,8H5.38L4.1,10.55L5.89,11.44L6.62,10H17.38L18.1,11.45L19.89,10.56L18.62,8M17.77,22H15.7L15.46,21.1L12,15.9L8.53,21.1L8.3,22H6.23L9.12,11H11.19L10.83,12.35L12,14.1L13.16,12.35L12.81,11H14.88L17.77,22M11.4,15L10.5,13.65L9.32,18.13L11.4,15M14.68,18.12L13.5,13.64L12.6,15L14.68,18.12Z"/></svg>
            <span class="ha-e-val" id="ev-grid">-- W</span>
            <span class="ha-e-sub" id="ev-grid-dir">--</span>
          </div>
          <span class="ha-e-label">Grid</span>
        </div>
        <div class="ha-e-node home">
          <div class="ha-e-circle c-home" data-hist="house">
            <svg viewBox="0 0 24 24" width="22" height="22"><path fill="currentColor" d="M10,20V14H14V20H19V12H22L12,3L2,12H5V20H10Z"/></svg>
            <span class="ha-e-val" id="ev-home">-- W</span>
          </div>
          <span class="ha-e-label">Home</span>
        </div>
        <div class="ha-e-node battery">
          <div class="ha-e-circle c-battery" data-hist="bat_soc">
            <svg viewBox="0 0 24 24" width="20" height="20"><path fill="#4db6ac" d="M16.67,4H15V2H9V4H7.33A1.33,1.33 0 0,0 6,5.33V20.67C6,21.4 6.6,22 7.33,22H16.67A1.33,1.33 0 0,0 18,20.67V5.33C18,4.6 17.4,4 16.67,4Z"/></svg>
            <span class="ha-e-val" id="ev-bat">-- %</span>
            <span class="ha-e-sub" id="ev-bat-dec" data-hist="bat_power">--</span>
          </div>
          <span class="ha-e-label">Battery</span>
        </div>
        <svg class="ha-e-lines" viewBox="0 0 100 100" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg">
          <path id="epl-solar"      class="ha-e-path" d="M50,10 C50,35 90,35 90,50"/>
          <path id="epl-return"     class="ha-e-path" d="M50,10 C50,35 10,35 10,50"/>
          <path id="epl-grid"       class="ha-e-path" d="M10,50 H90"/>
          <path id="epl-bat-home"   class="ha-e-path" d="M50,90 C50,65 90,65 90,50"/>
          <path id="epl-bat-grid"   class="ha-e-path" d="M50,90 C50,65 10,65 10,50"/>
          <path id="epl-solar-bat"  class="ha-e-path" d="M50,10 C50,35 50,65 50,90"/>
          <path id="epl-grid-bat"   class="ha-e-path" d="M10,50 C10,65 50,65 50,90"/>
          <circle r="1.8" class="d-solar"     id="edot-solar"     style="display:none"><animateMotion dur="2.8s" repeatCount="indefinite" calcMode="linear"><mpath xlink:href="#epl-solar"/></animateMotion></circle>
          <circle r="1.8" class="d-return"    id="edot-return"    style="display:none"><animateMotion dur="3.2s" repeatCount="indefinite" calcMode="linear"><mpath xlink:href="#epl-return"/></animateMotion></circle>
          <circle r="1.8" class="d-grid"      id="edot-grid"      style="display:none"><animateMotion dur="4s"   repeatCount="indefinite" calcMode="linear"><mpath xlink:href="#epl-grid"/></animateMotion></circle>
          <circle r="1.8" class="d-bat-home"  id="edot-bat-home"  style="display:none"><animateMotion dur="3.5s" repeatCount="indefinite" calcMode="linear"><mpath xlink:href="#epl-bat-home"/></animateMotion></circle>
          <circle r="1.8" class="d-bat-grid"  id="edot-bat-grid"  style="display:none"><animateMotion dur="4s"   repeatCount="indefinite" calcMode="linear"><mpath xlink:href="#epl-bat-grid"/></animateMotion></circle>
          <circle r="1.8" class="d-solar"     id="edot-solar-bat" style="display:none"><animateMotion dur="3s"   repeatCount="indefinite" calcMode="linear"><mpath xlink:href="#epl-solar-bat"/></animateMotion></circle>
          <circle r="1.8" class="d-grid"      id="edot-grid-bat"  style="display:none"><animateMotion dur="3.5s" repeatCount="indefinite" calcMode="linear"><mpath xlink:href="#epl-grid-bat"/></animateMotion></circle>
        </svg>
      </div>
    </div>
    <div class="card">
      <div class="card-label" style="margin-bottom:.5rem">Power sources</div>
      <div style="position:relative;height:340px;width:100%;overflow:hidden">
        <canvas id="power-chart" style="width:100%!important"></canvas>
      </div>
    </div>
  </div>

  <div class="updated" id="updated"></div>
</div>

<!-- CONSUMPTION PAGE (energy in kWh & cost in €) -->
<div id="page-consumption" class="page">
  <!-- Period totals (kWh) for the selected day/month/year -->
  <div class="grid" style="margin-bottom:.75rem">
    <div class="card" data-hist="kwh_in"><div class="card-label" style="color:#488fc2" data-i18n="cs_grid">Grid</div><div class="card-value" id="cs-grid">--</div><div class="card-sub" id="cs-grid-sub" data-hist="kwh_out">&#8593; --</div></div>
    <div class="card" data-hist="kwh_house"><div class="card-label" style="color:var(--accent)" data-i18n="cs_house">House</div><div class="card-value" id="cs-house">--</div><div class="card-sub" data-i18n="cs_consumed">consumed</div></div>
    <div class="card" data-hist="kwh_solar"><div class="card-label" style="color:#ff9800" data-i18n="cs_solar">Solar</div><div class="card-value" id="cs-solar">--</div><div class="card-sub" data-i18n="cs_produced">produced</div></div>
    <div class="card" data-hist="kwh_charge"><div class="card-label" style="color:#4db6ac" data-i18n="cs_battery">Battery</div><div class="card-value" id="cs-battery">--</div><div class="card-sub" id="cs-battery-sub" data-hist="kwh_discharge">&#8593; --</div></div>
  </div>
  <!-- Period cost totals (€) for the selected day/month/year -->
  <div class="grid" style="margin-bottom:.75rem">
    <div class="card"><div class="card-label" style="color:#10b981" data-i18n="cs_revenue">Revenue</div><div class="card-value" id="cs-revenue">--</div><div class="card-sub" data-i18n="cs_exported_rev">exported</div></div>
    <div class="card"><div class="card-label" style="color:#ef4444" data-i18n="cs_cost">Expenses</div><div class="card-value" id="cs-cost">--</div><div class="card-sub" data-i18n="cs_imported_cost">imported</div></div>
    <div class="card"><div class="card-label" data-i18n="cs_net">Total</div><div class="card-value" id="cs-net">--</div><div class="card-sub" id="cs-net-sub" data-i18n="cs_net_sub">net cost</div></div>
  </div>
  <div class="section-title" data-i18n="consumption_cost">Consumption &amp; Cost</div>
  <div class="dual-grid">
    <div class="card">
      <div class="card-label" style="margin-bottom:.5rem" data-i18n="consumption_kwh">Consumption (kWh)</div>
      <div class="chart-wrap" style="height:320px"><canvas id="kwhChart"></canvas></div>
      <div class="updated" id="kwh-updated"></div>
    </div>
    <div class="card">
      <div class="card-label" style="margin-bottom:.5rem" data-i18n="price_paid">Price paid (€)</div>
      <div class="chart-wrap" style="height:320px"><canvas id="priceChart"></canvas></div>
      <div class="updated" id="price-updated"></div>
    </div>
  </div>
  <!-- Global period filter — drives the cards & both charts above (HA-style) -->
  <div class="hist-bar">
    <button class="ha-icon-btn" onclick="openHistPicker()" title="Select period">
      <svg viewBox="0 0 24 24"><path d="M19,19H5V8H19M16,1V3H8V1H6V3H5C3.89,3 3,3.89 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19V5C21,3.89 20.1,3 19,3H18V1M17,12H12V17H17V12Z"/></svg>
    </button>
    <div class="hist-range-label" id="histRangeLabel" onclick="openHistPicker()">--</div>
    <button class="ha-now-btn" data-i18n="now" onclick="histToday()">Now</button>
    <button class="ha-icon-btn" onclick="stepHist(-1)" title="Previous">
      <svg viewBox="0 0 24 24"><path d="M15.41,16.58L10.83,12L15.41,7.41L14,6L8,12L14,18L15.41,16.58Z"/></svg>
    </button>
    <button class="ha-icon-btn" onclick="stepHist(1)" title="Next">
      <svg viewBox="0 0 24 24"><path d="M8.59,16.58L13.17,12L8.59,7.41L10,6L16,12L10,18L8.59,16.58Z"/></svg>
    </button>
  </div>
</div>

<!-- HA-style period popover (presets + calendar range picker) -->
<div class="hist-overlay" id="histOverlay" onclick="if(event.target===this)closeHistPicker()">
  <div class="hist-pop">
    <div class="hist-presets" id="histPresets"></div>
    <div class="hist-cal">
      <div class="cal-head">
        <button class="ha-icon-btn" onclick="calStep(-1)" title="Previous month"><svg viewBox="0 0 24 24"><path d="M15.41,16.58L10.83,12L15.41,7.41L14,6L8,12L14,18L15.41,16.58Z"/></svg></button>
        <div class="cal-title" id="calTitle"></div>
        <button class="ha-icon-btn" onclick="calStep(1)" title="Next month"><svg viewBox="0 0 24 24"><path d="M8.59,16.58L13.17,12L8.59,7.41L10,6L16,12L10,18L8.59,16.58Z"/></svg></button>
      </div>
      <div class="cal-grid" id="calGrid"></div>
      <div class="cal-actions">
        <button class="cal-btn-text" onclick="closeHistPicker()" data-i18n="cancel">Cancel</button>
        <button class="cal-btn-primary" onclick="selectHistRange()" data-i18n="select">Select</button>
      </div>
    </div>
  </div>
</div>

<!-- ANALYSIS PAGE (EPEX market + 24h forecast + battery plan) -->
<div id="page-analysis" class="page">
  <div class="section-title" data-i18n="epex_prices">EPEX SPOT prices</div>
  <div class="energy-layout">
    <div>
      <div class="card" style="margin-bottom:.75rem">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:.5rem">
          <span class="card-label">Day-ahead</span>
          <div class="day-toggle">
            <button class="day-btn active" onclick="epexDay('today',this)">Today</button>
            <button class="day-btn" id="tmrw-btn" onclick="epexDay('tomorrow',this)" style="display:none">Tomorrow</button>
          </div>
        </div>
        <div class="epex-pills">
          <div class="pill"><div class="pill-label">Now</div><div class="pill-val" style="color:var(--yellow)" id="ep-now">--</div></div>
          <div class="pill"><div class="pill-label">Next</div><div class="pill-val" id="ep-next">--</div></div>
          <div class="pill"><div class="pill-label">Min</div><div class="pill-val" style="color:var(--green)" id="ep-min">--</div></div>
          <div class="pill"><div class="pill-label">Max</div><div class="pill-val" style="color:var(--red)" id="ep-max">--</div></div>
        </div>
        <div class="chart-wrap"><canvas id="epexChart"></canvas></div>
        <div class="no-epex" id="no-epex" style="display:none">
          No EPEX data &mdash; add your ENTSO-E token<br>in <strong>Add-on &rarr; Configuration</strong>.<br><br>
          <a href="https://transparency.entsoe.eu/usrm/user/createPublicUser" target="_blank" rel="noopener">&rarr; Get a free ENTSO-E token</a>
        </div>
        <div class="updated" id="ep-zone"></div>
      </div>
    </div>
    <div>
      <div class="card" style="max-height:340px;overflow:hidden">
        <div class="card-label" id="sched-title" style="margin-bottom:.4rem">Schedule &mdash; Today</div>
        <div style="max-height:290px;overflow-y:auto">
          <table class="price-table">
            <thead><tr><th>Time</th><th>€/kWh</th><th></th></tr></thead>
            <tbody id="sched-body"></tbody>
          </table>
        </div>
      </div>
    </div>
  </div>

  <!-- 24h forecast chart (solar + consumption) -->
  <div class="section-title" style="margin-top:.75rem"><span data-i18n="forecast_24h">24h forecast</span> <span id="fc-calib" style="font-size:.7rem;font-weight:400;color:var(--muted);text-transform:none;letter-spacing:0"></span></div>
  <div class="card">
    <div class="chart-wrap" style="height:200px"><canvas id="forecastChart"></canvas></div>
  </div>

  <!-- 24h optimized battery plan (from /api/forecast) -->
  <div class="section-title" style="margin-top:.75rem"><span data-i18n="battery_plan">24h battery plan</span> <span id="plan-status" style="font-size:.7rem;font-weight:400;color:var(--muted);text-transform:none;letter-spacing:0"></span></div>
  <div class="card">
    <div id="plan-empty" class="no-epex" style="display:none">
      Aucun plan disponible &mdash; n&eacute;cessite les prix EPEX et la configuration panneaux/batterie.
    </div>
    <div id="plan-wrap" style="max-height:360px;overflow-y:auto">
      <table class="price-table">
        <thead><tr><th>Heure</th><th>Action</th><th>kW</th><th>&euro;/kWh</th><th>Raison</th></tr></thead>
        <tbody id="plan-body"></tbody>
      </table>
    </div>
  </div>

  <!-- Réel vs Prévisionnel -->
  <div style="display:flex;flex-direction:column;align-items:center;gap:.5rem;margin-top:.75rem;margin-bottom:.3rem">
    <div class="section-title" style="margin:0" data-i18n="real_vs_fc">R&eacute;el vs Pr&eacute;visionnel</div>
    <div class="ha-period">
      <button class="ha-icon-btn" title="Select date">
        <svg viewBox="0 0 24 24"><path d="M19,19H5V8H19M16,1V3H8V1H6V3H5C3.89,3 3,3.89 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19V5C21,3.89 20.1,3 19,3H18V1M17,12H12V17H17V12Z"/></svg>
        <input type="date" id="analysisDate" onclick="this.showPicker&&this.showPicker()" onchange="loadAnalysisComparison()">
      </button>
      <button class="ha-now-btn" data-i18n="now" onclick="analysisToday()">Now</button>
      <button class="ha-icon-btn" onclick="stepAnalysisDate(-1)" title="Previous">
        <svg viewBox="0 0 24 24"><path d="M15.41,16.58L10.83,12L15.41,7.41L14,6L8,12L14,18L15.41,16.58Z"/></svg>
      </button>
      <div class="ha-period-label" id="analysisDateLabel">--</div>
      <button class="ha-icon-btn" onclick="stepAnalysisDate(1)" title="Next">
        <svg viewBox="0 0 24 24"><path d="M8.59,16.58L13.17,12L8.59,7.41L10,6L16,12L10,18L8.59,16.58Z"/></svg>
      </button>
    </div>
  </div>
  <div class="card">
    <div class="chart-wrap" style="height:220px"><canvas id="comparisonChart"></canvas></div>
    <div class="updated" id="comparison-updated"></div>
  </div>

</div>

<div class="toast" id="toast">Saved!</div>

<script>
const BASE = window.location.pathname.replace(/[\/]+$/, "");

(function(){
  try {
    const ps = window.parent.getComputedStyle(window.parent.document.documentElement);
    const map = {'--bg':'--primary-background-color','--card':'--card-background-color',
                 '--border':'--divider-color','--text':'--primary-text-color',
                 '--muted':'--secondary-text-color','--accent':'--primary-color'};
    const root = document.documentElement;
    for (const [l,h] of Object.entries(map)) {
      const v = ps.getPropertyValue(h).trim();
      if (v) root.style.setProperty(l, v);
    }
  } catch(e) {}
})();

// Apply the (HA) theme colours to all Chart.js charts, so graphs match the
// dashboard in both light and dark mode instead of using hard-coded greys.
(function(){
  if (typeof Chart === 'undefined') return;
  const css = getComputedStyle(document.documentElement);
  const muted  = css.getPropertyValue('--muted').trim()  || '#6b7280';
  const border = css.getPropertyValue('--border').trim() || 'rgba(128,128,128,0.2)';
  Chart.defaults.color = muted;          // tick labels + legend text
  Chart.defaults.borderColor = border;   // grid lines + axis borders
  Chart.defaults.font.family = 'system-ui, -apple-system, sans-serif';
})();

// ── i18n: follow Home Assistant's language when possible (en + fr provided, extensible) ──
const I18N = {
  en: { tab_live:'Live', tab_consumption:'Consumption', tab_analysis:'Analysis',
        force_charge:'Force charge', force_discharge:'Force discharge', force_car:'Charge', force_stop:'Stop',
        force_on_charge:'Charging until', force_on_discharge:'Discharging until', force_on_car:'Car charging, until done or',
        force_full:'Until done', force_no_switch:'Set the battery and charger switches in Settings first', force_no_soc:'Battery SOC unavailable',
        force_battery_full:'Battery already full', force_battery_empty:'Battery already at minimum SOC', force_car_not_ready:'Car not plugged in or already charged', force_error:'Command failed',
        mode:'Mode', live_readings:'Live readings', decisions:'Decisions', last_reason:'Last decision reason',
        consumption_cost:'Consumption & Cost', consumption_kwh:'Consumption (kWh)', price_paid:'Price paid (€)',
        p_hour:'Hour', p_day:'Day', p_year:'Year',
        p_today:'Today', p_yesterday:'Yesterday', p_this_week:'This week', p_this_month:'This month',
        p_this_quarter:'This quarter', p_this_year:'This year', p_last7:'Last 7 days', p_last30:'Last 30 days',
        p_last365:'Last 365 days', p_last12m:'Last 12 months', cancel:'Cancel', select:'Select', net:'Net',
        epex_prices:'EPEX SPOT prices', forecast_24h:'24h forecast', battery_plan:'24h battery plan',
        self_solar:'Solar self-use', imported:'Imported (kWh)', exported:'Exported (kWh)', cost:'Cost (€)', revenue:'Revenue (€)',
        fc_solar:'Forecast solar (kW)', fc_conso:'Forecast consumption (kW)',
        act_charge:'Charge', act_discharge:'Discharge', act_idle:'Idle', act_standby:'Hold',
        updated:'updated', solar_fc_on:'solar forecast', solar_fc_off:'no solar forecast',
        hist_ok:'consumption history OK', hist_default:'default consumption', days:'days', fc_error:'consumption forecast error',
        calib_learn:'solar calibration learning…', calib_home:'home calibration', calib_cells:'cells learned', calib_today:'today',
        cs_grid:'Grid', cs_house:'House', cs_solar:'Solar', cs_battery:'Battery', cs_consumed:'consumed', cs_produced:'produced',
        cs_revenue:'Revenue', cs_cost:'Expenses', cs_net:'Total', cs_exported_rev:'exported', cs_imported_cost:'imported', cs_net_sub:'net cost', cs_net_credit:'net credit', now:'Now',
        bars:'bars', error:'Error', real_vs_fc:'Real vs Forecast', real_solar:'Solar (actual)', real_conso:'Consumption (actual)' },
  fr: { tab_live:'Live', tab_consumption:'Consommation', tab_analysis:'Analyse',
        force_charge:'Forcer la charge', force_discharge:'Forcer la décharge', force_car:'Charger', force_stop:'Arrêter',
        force_on_charge:"Charge jusqu'à", force_on_discharge:"Décharge jusqu'à", force_on_car:'Voiture en charge, au plus tard',
        force_full:"Jusqu'au bout", force_no_switch:"Configurez d'abord les interrupteurs de la batterie et de la borne", force_no_soc:'SOC de la batterie indisponible',
        force_battery_full:'Batterie déjà pleine', force_battery_empty:'Batterie déjà au SOC minimum', force_car_not_ready:'Voiture non branchée ou déjà chargée', force_error:'Échec de la commande',
        mode:'Mode', live_readings:'Mesures en direct', decisions:'Décisions', last_reason:'Dernière décision',
        consumption_cost:'Consommation & Coût', consumption_kwh:'Consommation (kWh)', price_paid:'Prix payé (€)',
        p_hour:'Heure', p_day:'Jour', p_year:'Année',
        p_today:'Aujourd\\'hui', p_yesterday:'Hier', p_this_week:'Cette semaine', p_this_month:'Ce mois',
        p_this_quarter:'Ce trimestre', p_this_year:'Cette année', p_last7:'7 derniers jours', p_last30:'30 derniers jours',
        p_last365:'365 derniers jours', p_last12m:'12 derniers mois', cancel:'Annuler', select:'Sélectionner', net:'Net',
        epex_prices:'Prix EPEX SPOT', forecast_24h:'Prévisions 24h', battery_plan:'Plan batterie 24h',
        self_solar:'Autoconso. solaire', imported:'Importé (kWh)', exported:'Exporté (kWh)', cost:'Coût (€)', revenue:'Revenu (€)',
        fc_solar:'Solaire prévu (kW)', fc_conso:'Conso prévue (kW)',
        act_charge:'Charge', act_discharge:'Décharge', act_idle:'Repos', act_standby:'Réserve',
        updated:'màj', solar_fc_on:'prévision solaire', solar_fc_off:'sans prévision solaire',
        hist_ok:'historique conso OK', hist_default:'conso par défaut', days:'jours', fc_error:'erreur prévision conso',
        calib_learn:'calibration solaire en apprentissage…', calib_home:'calibration maison', calib_cells:'cellules apprises', calib_today:'aujourd\\'hui',
        cs_grid:'Réseau', cs_house:'Maison', cs_solar:'Solaire', cs_battery:'Batterie', cs_consumed:'consommé', cs_produced:'produit',
        cs_revenue:'Revenu', cs_cost:'Dépenses', cs_net:'Total', cs_exported_rev:'exporté', cs_imported_cost:'importé', cs_net_sub:'coût net', cs_net_credit:'crédit net', now:'Auj.',
        bars:'barres', error:'Erreur', real_vs_fc:'Réel vs Prévisionnel', real_solar:'Solaire (réel)', real_conso:'Consommation (réelle)' },
};
const LANG = (function(){ try { const l=(window.parent.document.documentElement.lang||navigator.language||'en').slice(0,2).toLowerCase(); return I18N[l]?l:'en'; } catch(e){ return 'en'; } })();
function t(k){ return (I18N[LANG] && I18N[LANG][k]) || I18N.en[k] || k; }
function applyI18n(){ document.querySelectorAll('[data-i18n]').forEach(function(el){ const v=t(el.getAttribute('data-i18n')); if(v) el.textContent=v; }); }

let _epexData = null, _epexChartInst = null, _epexDay = 'today';

function showPage(name) {
  const valid = { live: 1, consumption: 1, analysis: 1, settings: 1 };
  if (!valid[name]) name = "live";
  document.querySelectorAll(".page").forEach(p => p.classList.remove("active"));
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.page === name));
  const pg = document.getElementById("page-" + name);
  if (pg) pg.classList.add("active");
  // Remember the tab across reloads: the URL hash is lost when HA Ingress
  // reloads the iframe, so persist to localStorage as well.
  if (location.hash !== "#" + name) location.hash = name;
  try { localStorage.setItem("ha_ems_tab", name); } catch (e) {}
  if (name === "settings") loadSettings();
  if (name === "live") loadPowerChart();
  if (name === "consumption") loadEnergyHistory();
  if (name === "analysis") { if (!_epexData) loadEpex(); loadForecast(); loadAnalysisComparison(); }
}
window.addEventListener("hashchange", () => showPage((location.hash || "").replace("#", "")));

function showToast() {
  const t = document.getElementById("toast");
  t.style.display = "block";
  setTimeout(() => t.style.display = "none", 2500);
}

function badge(val, map) {
  const cfg = map[val] || {cls:"gray", label: val||"--"};
  return '<span class="badge badge-'+cfg.cls+'">'+cfg.label+'</span>';
}
const BAT_MAP = {charge:{cls:"green",label:"Charging"},discharge:{cls:"yellow",label:"Discharging"},standby:{cls:"blue",label:"Standby"},idle:{cls:"gray",label:"Idle"}};
const EV_MAP  = {charge:{cls:"green",label:"Charging"},pause:{cls:"gray",label:"Paused"}};

// Click a figure → Home Assistant's own "more info" dialog (history graph).
// The dashboard runs in a same-origin Ingress iframe, so the event can be sent
// to the HA frontend; opened outside HA, fall back to its History page.
let _histEntities = {};
function markHistory(entities) {
  _histEntities = entities;
  document.querySelectorAll('[data-hist]').forEach(el =>
    el.classList.toggle('has-hist', !!entities[el.dataset.hist]));
}
function openHistory(entityId) {
  try {
    const ha = window.parent !== window && window.parent.document.querySelector('home-assistant');
    if (ha) {
      ha.dispatchEvent(new window.parent.CustomEvent('hass-more-info',
        {bubbles:true, composed:true, detail:{entityId:entityId}}));
      return;
    }
  } catch(e) {}
  window.open('/history?entity_id='+encodeURIComponent(entityId), '_blank');
}
document.addEventListener('click', ev => {
  const el = ev.target.closest('.has-hist');
  if (el) openHistory(_histEntities[el.dataset.hist]);
});

let _forceErr = '', _forceBusy = false;
function renderForce(d) {
  const box = document.getElementById('forceBtns');
  const defs = d.force ? [['⚡ '+t('force_stop'), 'stop', 0]]
    : (d.force_evs||[]).map(e => ['🚗 '+t('force_car')+' '+e.name, 'car', e.id])
      // In the automatic modes the EMS already runs the battery.
      .concat(d.mode === 'manual' || d.mode === 'off'
        ? [['⚡ '+t('force_charge'), 'charge', 0], ['🔋 '+t('force_discharge'), 'discharge', 0]] : []);
  box.replaceChildren(...defs.map(([label, action, ev]) => {
    const b = document.createElement('button');
    b.className = 'mode-btn' + (d.force ? ' active' : '');
    b.dataset.force = action;
    b.textContent = label;
    b.disabled = _forceBusy;
    b.onclick = () => sendForce(action, ev);
    return b;
  }));
  document.getElementById('forceMin').style.display = d.force || !defs.length ? 'none' : '';
  document.getElementById('forceMsg').textContent = d.force
    ? t('force_on_'+d.force)+' '+(d.force_until||'').slice(11,16) : _forceErr;
}
async function sendForce(action, ev) {
  if (_forceBusy) return;
  _forceBusy = true; _forceErr = '';
  document.querySelectorAll('#forceBtns button').forEach(b => b.disabled = true);
  try {
    const r = await fetch(BASE+'/api/force', {method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:action, ev:ev, minutes:+document.getElementById('forceMin').value})});
    if (!r.ok) {
      const k = 'force_' + (await r.json().catch(()=>({}))).error;
      _forceErr = t(I18N.en[k] ? k : 'force_error');
    }
  } catch(e) { _forceErr = t('force_error'); }
  _forceBusy = false;
  await refresh();
}

async function refresh() {
  try {
    const d = await fetch(BASE+"/api/state").then(r=>r.json());
    document.getElementById("solar").textContent   = d.solar_w ?? "--";
    document.getElementById("grid").textContent    = d.grid_w ?? "--";
    document.getElementById("surplus").textContent = d.solar_surplus_w ?? "--";
    document.getElementById("batSoc").textContent  = d.battery_soc!=null ? d.battery_soc+"%" : "--";
    document.getElementById("tariff").textContent = d.tariff!=null ? d.tariff.toFixed(3) : "--";
    const sellSub = document.getElementById("tariff-sell-sub");
    if (sellSub) sellSub.textContent = d.tariff_injection!=null ? "€/kWh buy · sell "+d.tariff_injection.toFixed(3) : "€/kWh";
    document.getElementById("batDecision").innerHTML = badge(d.battery, BAT_MAP);
    renderEvCards(d.evs || []);
    document.getElementById("reason").textContent  = d.reason || "--";
    document.getElementById("updated").textContent = "Updated: "+(d.updated_at||"--");
    document.querySelectorAll(".mode-btn[data-mode]").forEach(b => b.classList.toggle("active", b.dataset.mode===d.mode));
    updateFlow(d);
    markHistory(d.entities || {});
    renderForce(d);
  } catch(e) { console.error(e); }
}

function updateFlow(d) {
  const set  = (id,v) => { const el=document.getElementById(id); if(el) el.textContent=v; };
  const show = (id,on) => { const el=document.getElementById(id); if(el) el.style.display = on ? 'inline' : 'none'; };
  const setFlow = (pathId, dotId, active, color) => {
    const p = document.getElementById(pathId);
    const d2 = document.getElementById(dotId);
    if (p)  p.style.stroke  = active ? color : 'transparent';
    if (d2) d2.style.display = active ? 'inline' : 'none';
  };

  const solar   = d.solar_w ?? 0;
  const grid    = d.grid_w  ?? 0;
  const batSoc  = d.battery_soc;
  const batDec  = d.battery || 'idle';
  const batW    = d.battery_w;

  // battery_w: negative = charging, positive = discharging (Solis convention)
  const batDischarging = batW != null ? batW >  50  : batDec === 'discharge';
  const batCharging    = batW != null ? batW < -50  : batDec === 'charge';

  // house_w comes directly from sensor; fallback to energy balance only if sensor not configured
  const homeEst = d.house_w ?? Math.max(0, solar + grid + (batW ?? 0));

  const gridDir = grid > 0 ? 'Import' : grid < 0 ? 'Export' : 'Idle';
  const batSub  = batW!=null ? (batW>50?'↑ '+batW+' W':batW<-50?'↓ '+Math.abs(batW)+' W':'idle') : batDec;

  // Flow diagram nodes
  set('ev-solar',    solar > 0 ? solar+' W' : '0 W');
  set('ev-grid',     Math.abs(grid)+' W');
  set('ev-grid-dir', gridDir);
  set('ev-home',     homeEst > 0 ? Math.round(homeEst)+' W' : '-- W');
  set('ev-bat',      batSoc!=null ? batSoc+'%' : '--');
  set('ev-bat-dec',  batSub);

  // Stat cards on energy tab
  set('ec-solar',    (d.solar_w ?? '--')+' W');
  set('ec-grid',     Math.abs(grid)+' W');
  set('ec-grid-dir', gridDir);
  set('ec-home',     homeEst > 0 ? Math.round(homeEst)+' W' : '-- W');
  set('ec-bat',      batSoc!=null ? batSoc+'%' : '--');
  set('ec-bat-dec',  batSub);

  // Animated flow paths: show path stroke + dot only when flow is active
  // PV→Grid export is orange (solar power), Grid→Home import is blue
  setFlow('epl-solar',    'edot-solar',    solar > 50,                   '#ff9800');
  setFlow('epl-return',   'edot-return',   grid < -50,                   '#ff9800');
  setFlow('epl-grid',     'edot-grid',     grid >  50,                   '#488fc2');
  setFlow('epl-bat-home', 'edot-bat-home', batDischarging,               '#4db6ac');
  setFlow('epl-bat-grid', 'edot-bat-grid', batDischarging && grid < -50, '#4db6ac');
  setFlow('epl-solar-bat', 'edot-solar-bat', batCharging,                '#ff9800');
  setFlow('epl-grid-bat',  'edot-grid-bat',  batCharging && grid > 50,   '#488fc2');
}

document.querySelectorAll(".mode-btn[data-mode]").forEach(btn => {
  btn.addEventListener("click", async () => {
    await fetch(BASE+"/api/mode", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mode:btn.dataset.mode})});
    await refresh();
  });
});

// Settings
const FIELD_UNITS = {
  solar_power_sensor:        ['W','kW','watt','watts'],
  grid_power_sensor:         ['W','kW','watt','watts'],
  house_power_sensor:        ['W','kW','watt','watts'],
  battery_power_sensor:      ['W','kW','watt','watts'],
  battery_soc_sensor:        ['%'],
  tariff_sensor:             ['EUR/kWh','€/kWh','$/kWh','USD/kWh','ct/kWh'],
  grid_import_energy_sensor:      ['kWh','Wh','MWh'],
  grid_export_energy_sensor:      ['kWh','Wh','MWh'],
  solar_energy_sensor:            ['kWh','Wh','MWh'],
  house_energy_sensor:            ['kWh','Wh','MWh'],
  battery_charge_energy_sensor:   ['kWh','Wh','MWh'],
  battery_discharge_energy_sensor:['kWh','Wh','MWh'],
};
const SWITCH_FIELDS = ['battery_charge_switch','battery_discharge_switch','battery_standby_switch'];
// Numeric limits: sensors, but also the inverter's number / input_number entities
const NUMBER_FIELDS = {
  battery_max_charge_entity:    ['W','kW','A'],
  battery_max_discharge_entity: ['W','kW','A'],
  battery_min_soc_entity:       ['%'],
  battery_max_soc_entity:       ['%'],
};
const COMBO_FIELDS  = [...Object.keys(FIELD_UNITS), ...SWITCH_FIELDS, ...Object.keys(NUMBER_FIELDS)];

function shorten(val) { return val ? (val.split('.').slice(1).join('.')||val) : '—'; }

function setupCombo(fieldKey, allEntities, currentVal, isSwitch, wantedUnits) {
  const input = document.getElementById('s_'+fieldKey);
  const list  = document.getElementById('sl_'+fieldKey);
  if (!input || !list) return;

  if (isSwitch === undefined || isSwitch === null)
    isSwitch = SWITCH_FIELDS.includes(fieldKey) ? true : (NUMBER_FIELDS[fieldKey] ? 'number' : false);
  if (!wantedUnits) wantedUnits = FIELD_UNITS[fieldKey] || NUMBER_FIELDS[fieldKey] || [];

  let pool;
  if (isSwitch === 'number') {
    const numeric = allEntities.filter(e => /^(sensor|number|input_number)[.]/.test(e.entity_id));
    const pref = numeric.filter(e => wantedUnits.some(u => (e.unit||'').trim() === u));
    pool = pref.length ? pref : numeric;
  } else if (isSwitch === 'binary') {
    pool = allEntities.filter(e => e.entity_id.startsWith('binary_sensor.')||e.entity_id.startsWith('sensor.'));
  } else if (isSwitch === 'time') {
    pool = allEntities.filter(e => /^(sensor|time|datetime|input_datetime)[.]/.test(e.entity_id));
  } else if (isSwitch) {
    pool = allEntities.filter(e => e.entity_id.startsWith('switch.')||e.entity_id.startsWith('input_boolean.'));
  } else if (wantedUnits.length) {
    const pref = allEntities.filter(e =>
      e.entity_id.startsWith('sensor.') &&
      wantedUnits.some(u => (e.unit||'').toLowerCase().includes(u.toLowerCase()))
    );
    pool = pref.length ? pref : allEntities.filter(e => e.entity_id.startsWith('sensor.'));
  } else {
    pool = allEntities.filter(e => e.entity_id.startsWith('sensor.'));
  }

  input.dataset.value = currentVal || '';
  const findName = id => { const e = allEntities.find(x=>x.entity_id===id); return e ? (e.friendly_name||e.entity_id) : id; };
  input.value = currentVal ? findName(currentVal) : '';

  function renderList(q) {
    const lq = q.toLowerCase().trim();
    const matches = pool.filter(e =>
      !lq ||
      e.entity_id.toLowerCase().includes(lq) ||
      (e.friendly_name||'').toLowerCase().includes(lq)
    ).slice(0, 50);
    list.innerHTML =
      '<li data-id="" class="cl-none">— none —</li>' +
      matches.map(e => {
        const name = (e.friendly_name && e.friendly_name !== e.entity_id) ? e.friendly_name : e.entity_id;
        const unit = e.unit ? '<span class="cl-unit">'+e.unit+'</span>' : '';
        return '<li data-id="'+e.entity_id+'"><span class="cl-name">'+name+'</span><span class="cl-sub">'+e.entity_id+'</span>'+unit+'</li>';
      }).join('');
    list.style.display = 'block';
  }

  input.addEventListener('focus', () => { input.value = ''; renderList(''); });
  input.addEventListener('input', () => { input.dataset.value = ''; renderList(input.value); });
  input.addEventListener('keydown', ev => { if (ev.key === 'Escape') { list.style.display = 'none'; input.blur(); } });
  input.addEventListener('blur', () => {
    setTimeout(() => { list.style.display = 'none'; }, 200);
    const sel = input.dataset.value;
    input.value = sel ? findName(sel) : '';
  });
  list.addEventListener('mousedown', ev => {
    ev.preventDefault();
    const li = ev.target.closest('li'); if (!li) return;
    input.dataset.value = li.dataset.id;
    currentVal          = li.dataset.id;
    input.value         = li.dataset.id ? findName(li.dataset.id) : '';
    list.style.display  = 'none';
  });
}

function getComboValue(fieldKey) {
  const input = document.getElementById('s_'+fieldKey);
  return input ? input.dataset.value : '';
}

let _allEntities = [];

async function loadSettings() {
  const [settingsRes, entitiesRes] = await Promise.all([
    fetch(BASE+"/api/settings").then(r=>r.json()),
    fetch(BASE+"/api/entities").then(r=>r.json()),
  ]);
  _allEntities = entitiesRes.entities || [];

  const COMBO_FIELDS_NO_EV = COMBO_FIELDS.slice();
  for (const key of COMBO_FIELDS_NO_EV) {
    setupCombo(key, _allEntities, settingsRes[key] || '');
    const v = document.getElementById("v_"+key);
    if (v) v.textContent = shorten(settingsRes[key]);
  }

  const numFmt = {
    battery_max_charge_w:   v=>v+' W',      battery_max_discharge_w: v=>v+' W',
    battery_min_soc:        v=>v+'%',       battery_max_soc:         v=>v+'%',
    cheap_threshold:        v=>v+' €/kWh', expensive_threshold: v=>v+' €/kWh',
    cheap_hysteresis:       v=>v+' €/kWh', expensive_hysteresis: v=>v+' €/kWh',
    cheap_lookahead_slots:  v=>v+' slots',
    update_interval:        v=>v+'s',
    tariff_a_consumption:   v=>'×'+v,  tariff_b_consumption:    v=>(v>=0?'+':'')+v+' €/kWh',
    tariff_a_injection:     v=>'×'+v,  tariff_b_injection:      v=>(v>=0?'+':'')+v+' €/kWh',
  };
  for (const [key,fmt] of Object.entries(numFmt)) {
    const el = document.getElementById("s_"+key); if (el&&settingsRes[key]!=null) el.value = settingsRes[key];
    const v  = document.getElementById("v_"+key); if (v&&settingsRes[key]!=null)  v.textContent = fmt(settingsRes[key]);
  }
  // Effective value, with a 🔗 when it follows an entity
  const eff = settingsRes._effective_battery || {};
  const effVal = (k, fixed, unit) => {
    const linked = settingsRes['battery_' + k + '_entity'];
    const v = eff[k + (k.startsWith('max_c') || k.startsWith('max_d') ? '_w' : '')] ?? settingsRes[fixed];
    return (v != null ? Math.round(v) : '?') + unit + (linked ? ' 🔗' : '');
  };
  const socRange  = document.getElementById("v_battery_soc_range");
  if (socRange)  socRange.textContent  = effVal('min_soc','battery_min_soc','%')+' – '+effVal('max_soc','battery_max_soc','%');
  const maxCharge = document.getElementById("v_battery_max_charge_w");
  if (maxCharge) maxCharge.textContent = effVal('max_charge','battery_max_charge_w',' W')+' / '+effVal('max_discharge','battery_max_discharge_w',' W');
  const voltEl = document.getElementById('s_battery_nominal_voltage');
  if (voltEl && settingsRes.battery_nominal_voltage != null) voltEl.value = settingsRes.battery_nominal_voltage;
  const hystEl = document.getElementById("v_cheap_hysteresis");
  if (hystEl) hystEl.textContent = (settingsRes.cheap_hysteresis??'?')+' / '+(settingsRes.expensive_hysteresis??'?')+' €/kWh';
  const lookaheadEl = document.getElementById("v_cheap_lookahead_slots");
  if (lookaheadEl) lookaheadEl.textContent = (settingsRes.cheap_lookahead_slots??'?')+' slots';
  // Show Ax+B block only when values differ from defaults (a=1, b=0)
  const axbNonDefault = (settingsRes.tariff_a_consumption??1)!=1||(settingsRes.tariff_b_consumption??0)!=0
                      ||(settingsRes.tariff_a_injection??1)!=1  ||(settingsRes.tariff_b_injection??0)!=0;
  const axbViewBlock = document.getElementById("v_axb_block");
  if (axbViewBlock) axbViewBlock.style.display = axbNonDefault ? '' : 'none';
  const axbDetails = document.getElementById("axb_details");
  if (axbDetails) axbDetails.open = axbNonDefault;


  // Panel & Forecast settings
  const panelFmt = {
    battery_capacity_kwh: v => v + ' kWh',
    panel_kwp:            v => v + ' kWp',
    panel_tilt:           v => v + '°',
    panel_azimuth:        v => v + '°',
    latitude:             v => v,
    longitude:            v => v,
  };
  for (const [key, fmt] of Object.entries(panelFmt)) {
    const el = document.getElementById('s_' + key);
    if (el && settingsRes[key] != null) el.value = settingsRes[key];
  }
  const locEl = document.getElementById('v_panel_location');
  if (locEl) locEl.textContent =
    (settingsRes.latitude ?? 0) !== 0 || (settingsRes.longitude ?? 0) !== 0
      ? `${settingsRes.latitude ?? '?'} / ${settingsRes.longitude ?? '?'}`
      : 'Not configured';
  const specEl = document.getElementById('v_panel_spec');
  if (specEl) specEl.textContent = settingsRes.panel_kwp > 0
    ? `${settingsRes.panel_kwp} kWp · Tilt ${settingsRes.panel_tilt ?? 35}° · Az ${settingsRes.panel_azimuth ?? 0}°`
    : 'Not configured';
  const capEl = document.getElementById('v_battery_capacity_kwh');
  if (capEl) capEl.textContent = (settingsRes.battery_capacity_kwh ?? '?') + ' kWh';
  for (const k of ['battery_roundtrip_efficiency','battery_cycle_cost']) {
    const el = document.getElementById('s_' + k);
    if (el && settingsRes[k] != null) el.value = settingsRes[k];
  }
  const expEl = document.getElementById('s_allow_battery_export');
  if (expEl) expEl.value = settingsRes.allow_battery_export ? 'true' : 'false';
  const planEl = document.getElementById('v_planner');
  if (planEl) planEl.textContent = `${settingsRes.battery_roundtrip_efficiency ?? 85}% RT · wear ${settingsRes.battery_cycle_cost ?? 0.02} €/kWh · export ${settingsRes.allow_battery_export ? 'on' : 'off'}`;

  _currentEvs = settingsRes.evs || [];
  renderEvFleet(_currentEvs);
}

function toggleEdit(id) {
  const view = document.getElementById(id+'-view');
  const edit = document.getElementById(id+'-edit');
  if (!view||!edit) return;
  const editing = edit.style.display !== 'none';
  view.style.display = editing ? '' : 'none';
  edit.style.display = editing ? 'none' : '';
}

async function saveGroup(keys, groupId) {
  const body = {};
  const intKeys   = ['battery_max_charge_w','battery_max_discharge_w','battery_min_soc','battery_max_soc','update_interval','cheap_lookahead_slots','panel_tilt','panel_azimuth'];
  const floatKeys = ['battery_nominal_voltage','cheap_threshold','expensive_threshold','cheap_hysteresis','expensive_hysteresis','tariff_a_consumption','tariff_b_consumption','tariff_a_injection','tariff_b_injection','latitude','longitude','panel_kwp','battery_capacity_kwh','battery_roundtrip_efficiency','battery_cycle_cost'];
  const boolKeys  = ['allow_battery_export'];
for (const key of keys) {
    let val;
    if (COMBO_FIELDS.includes(key)) {
      val = getComboValue(key);
    } else {
      const el = document.getElementById('s_'+key); if (!el) continue;
      val = el.value;
    }
    if (val === undefined) continue;
    // An emptied entity picker clears the link; an empty number keeps the old value.
    if (val === '' && !COMBO_FIELDS.includes(key)) continue;
    body[key] = intKeys.includes(key) ? parseInt(val) : floatKeys.includes(key) ? parseFloat(val)
              : boolKeys.includes(key) ? (val === 'true') : val;
  }
  await fetch(BASE+'/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  await loadSettings();
  toggleEdit(groupId);
  showToast();
}

// EV Fleet
let _currentEvs = [];
let _evCounter = 0;

function renderEvFleet(evs) {
  const viewEl  = document.getElementById('ev-fleet-view');
  const emptyEl = document.getElementById('ev-fleet-empty');
  if (!viewEl) return;
  if (!evs.length) {
    viewEl.innerHTML = '';
    if (emptyEl) emptyEl.style.display = '';
  } else {
    if (emptyEl) emptyEl.style.display = 'none';
    viewEl.innerHTML = evs.map((ev,i) =>
      '<div class="sg-row"><span class="sg-key">🚗 '+(ev.name||'EV '+(i+1))+'</span><span class="sg-val">'+(shorten(ev.charger_switch)||'—')+'</span></div>'
    ).join('');
  }
  _evCounter = evs.length;
  const editEl = document.getElementById('ev-fleet-edit');
  if (!editEl) return;
  editEl.innerHTML = evs.map((ev,i) => _evEntryHtml(i, ev)).join('');
  evs.forEach((ev,i) => _setupEvCombos(i, ev));
}

function _evEntryHtml(i, ev) {
  ev = ev || {};
  return '<div class="ev-entry" id="ev-entry-'+i+'" data-idx="'+i+'" style="border:1px solid var(--border);border-radius:.5rem;padding:.6rem;margin-bottom:.5rem">'
    +'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:.4rem">'
    +'<strong style="font-size:.8rem">Vehicle '+(i+1)+'</strong>'
    +'<button class="pencil-btn" onclick="removeEv('+i+')" title="Remove">✕</button>'
    +'</div>'
    +'<div class="field"><label>Name</label><input type="text" id="ev_name_'+i+'" value="'+(ev.name||'')+'"></div>'
    +'<div class="field"><label>Charger switch</label><div class="combo"><input class="combo-input" id="s_ev_charger_'+i+'" placeholder="Search switch..." autocomplete="off"><ul class="combo-list" id="sl_ev_charger_'+i+'"></ul></div></div>'
    +'<div class="field"><label>SOC sensor (%)</label><div class="combo"><input class="combo-input" id="s_ev_soc_'+i+'" placeholder="Search % sensor..." autocomplete="off"><ul class="combo-list" id="sl_ev_soc_'+i+'"></ul></div></div>'
    +'<div class="field"><label>Charging power sensor (W) — recommended</label><div class="combo"><input class="combo-input" id="s_ev_power_'+i+'" placeholder="Search W sensor..." autocomplete="off"><ul class="combo-list" id="sl_ev_power_'+i+'"></ul></div></div>'
    +'<div class="field"><label>Plugged-in sensor (optional)</label><div class="combo"><input class="combo-input" id="s_ev_plug_'+i+'" placeholder="Search binary sensor..." autocomplete="off"><ul class="combo-list" id="sl_ev_plug_'+i+'"></ul></div></div>'
    +'<div class="field"><label>Target SOC from the car (%) — else “Fixed target” below</label><div class="combo"><input class="combo-input" id="s_ev_target_'+i+'" placeholder="Search the car charge limit..." autocomplete="off"><ul class="combo-list" id="sl_ev_target_'+i+'"></ul></div></div>'
    +'<div class="field"><label>Departure time from the car (optional — else “Ready by” below)</label><div class="combo"><input class="combo-input" id="s_ev_dep_'+i+'" placeholder="Search the car departure time..." autocomplete="off"><ul class="combo-list" id="sl_ev_dep_'+i+'"></ul></div></div>'
    +'<div class="ev-fields-grid">'
    +'<div class="field"><label>Fixed target (%)</label><input type="number" id="ev_target_soc_'+i+'" value="'+(ev.target_soc!=null?ev.target_soc:80)+'" min="20" max="100"></div>'
    +'<div class="field"><label>Ready by (time)</label><input type="time" id="ev_departure_'+i+'" value="'+(ev.departure_time||'07:00')+'"></div>'
    +'<div class="field"><label>Max (W)</label><input type="number" id="ev_max_w_'+i+'" value="'+(ev.max_charge_w!=null?ev.max_charge_w:7400)+'" min="1000" max="22000"></div>'
    +'<div class="field"><label>Capacité (kWh)</label><input type="number" id="ev_capacity_'+i+'" value="'+(ev.capacity_kwh!=null?ev.capacity_kwh:40)+'" min="5" max="200"></div>'
    +'<div class="field"><label>Min (W)</label><input type="number" id="ev_min_w_'+i+'" value="'+(ev.min_charge_w!=null?ev.min_charge_w:1400)+'" min="500" max="11000"></div>'
    +'</div></div>';
}

function _setupEvCombos(i, ev) {
  ev = ev || {};
  setupCombo('ev_charger_'+i, _allEntities, ev.charger_switch||'', true, null);
  setupCombo('ev_soc_'+i,     _allEntities, ev.soc_sensor||'',    false, ['%']);
  setupCombo('ev_power_'+i,   _allEntities, ev.power_sensor||'',  false, ['W','kW']);
  setupCombo('ev_plug_'+i,    _allEntities, ev.plug_sensor||'',   'binary', null);
  setupCombo('ev_target_'+i,  _allEntities, ev.target_soc_entity||'', 'number', ['%']);
  setupCombo('ev_dep_'+i,     _allEntities, ev.departure_entity||'',  'time', null);
}

function addEv() {
  const i = _evCounter++;
  const editEl = document.getElementById('ev-fleet-edit');
  if (!editEl) return;
  editEl.insertAdjacentHTML('beforeend', _evEntryHtml(i, {}));
  _setupEvCombos(i, {});
}

function removeEv(idx) {
  const entry = document.getElementById('ev-entry-'+idx);
  if (entry) entry.remove();
}

async function saveEvFleet() {
  const evs = [];
  document.querySelectorAll('.ev-entry').forEach(function(entry) {
    const i = entry.dataset.idx;
    evs.push({
      name:           document.getElementById('ev_name_'+i) ? document.getElementById('ev_name_'+i).value : 'EV',
      charger_switch: getComboValue('ev_charger_'+i),
      soc_sensor:     getComboValue('ev_soc_'+i),
      power_sensor:   getComboValue('ev_power_'+i),
      plug_sensor:    getComboValue('ev_plug_'+i),
      target_soc_entity: getComboValue('ev_target_'+i),
      departure_entity:  getComboValue('ev_dep_'+i),
      min_charge_w:   parseInt((document.getElementById('ev_min_w_'+i)||{value:1400}).value),
      target_soc:     parseInt((document.getElementById('ev_target_soc_'+i)||{value:80}).value),
      departure_time: (document.getElementById('ev_departure_'+i)||{value:'07:00'}).value,
      max_charge_w:   parseInt((document.getElementById('ev_max_w_'+i)||{value:7400}).value),
      capacity_kwh:   parseFloat((document.getElementById('ev_capacity_'+i)||{value:40}).value),
    });
  });
  await fetch(BASE+'/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({evs: evs})});
  await loadSettings();
  toggleEdit('sg-ev');
  showToast();
}

function renderEvCards(evs) {
  const socEl = document.getElementById('ev-soc-cards');
  const decEl = document.getElementById('ev-decision-cards');
  if (!socEl || !decEl) return;
  if (!evs.length) { socEl.innerHTML = ''; decEl.innerHTML = ''; return; }
  socEl.innerHTML = evs.map(function(ev, i) {
    return '<div class="card" data-hist="ev'+i+'_soc"><div class="card-label">'+ev.name+'</div>'
      +'<div class="card-value">'+(ev.soc!=null ? ev.soc+'%' : '--')+'</div>'
      +'<div class="card-sub">'+(ev.connected ? 'Connected' : 'Disconnected')
      +(ev.power_w != null && ev.power_w > 0 ? ' · ' + (ev.power_w/1000).toFixed(1) + ' kW' : '')
      +' · 🎯 '+ev.target_soc+'% @ '+ev.departure+'</div></div>';
  }).join('');
  decEl.innerHTML = evs.map(function(ev, i) {
    return '<div class="card" data-hist="ev'+i+'_decision"><div class="card-label">'+ev.name+'</div>'
      +'<div>'+badge(ev.decision, EV_MAP)+'</div>'
      +(ev.reason ? '<div class="card-sub">'+ev.reason+'</div>' : '')+'</div>';
  }).join('');
}

refresh();
setInterval(refresh, 10000);

// ENERGY TAB
async function loadEpex() {
  try { _epexData = await fetch(BASE+'/api/epex').then(r=>r.json()); } catch(e){}
  renderEpex();
}

function ct(v) { return v != null ? v.toFixed(4)+' €/kWh' : '--'; }

function renderEpex() {
  const d = _epexData;
  if (!d || d.error || !d.prices_today || !d.prices_today.length) {
    document.getElementById('no-epex').style.display='block';
    document.getElementById('epexChart').style.display='none';
    return;
  }
  document.getElementById('no-epex').style.display='none';
  document.getElementById('epexChart').style.display='block';
  document.getElementById('ep-now').textContent  = ct(d.current_price);
  document.getElementById('ep-next').textContent = ct(d.next_slot_price);
  document.getElementById('ep-min').textContent  = ct(d.today_min);
  document.getElementById('ep-max').textContent  = ct(d.today_max);
  document.getElementById('ep-zone').textContent = 'Zone: '+(d.zone||'--')+' · '+(d.slot_minutes||60)+' min';
  if (d.prices_tomorrow && d.prices_tomorrow.length)
    document.getElementById('tmrw-btn').style.display='';
  const slots = _epexDay==='today' ? d.prices_today : (d.prices_tomorrow||[]);
  drawEpexChart(slots);
  renderSchedule(slots);
}

function epexDay(day, btn) {
  _epexDay = day;
  document.querySelectorAll('.day-btn').forEach(b=>b.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('sched-title').textContent = 'Schedule — '+(day==='today'?'Today':'Tomorrow');
  if (!_epexData) return;
  const slots = day==='today' ? _epexData.prices_today : (_epexData.prices_tomorrow||[]);
  drawEpexChart(slots); renderSchedule(slots);
}

// Colour bounds: prefer the all-time historical min/max (fixed reference) so a
// cheap slot is always the same green regardless of the rest of the day; fall
// back to the displayed day's own range until enough history is collected.
function _priceBounds(slots) {
  const d = _epexData || {};
  if (d.hist_min != null && d.hist_max != null && d.hist_max > d.hist_min)
    return { mn: d.hist_min, mx: d.hist_max };
  return { mn: Math.min(...slots.map(s=>s.price_eur_kwh)), mx: Math.max(...slots.map(s=>s.price_eur_kwh)) };
}
// Continuous green→yellow→red gradient for a price within [mn, mx].
function _priceColor(price, mn, mx, alpha) {
  const r = mx>mn ? Math.max(0, Math.min(1, (price-mn)/(mx-mn))) : 0.5;
  const hue = 120 * (1 - r);   // 120=green → 0=red, passing through yellow at 60
  return 'hsla('+hue.toFixed(0)+',75%,45%,'+(alpha!=null?alpha:1)+')';
}

function drawEpexChart(slots) {
  if (!slots||!slots.length) return;
  const now = new Date();
  const b = _priceBounds(slots);
  const labels = slots.map(s=>new Date(s.start).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}));
  const vals   = slots.map(s=>+s.price_eur_kwh.toFixed(4));
  const isCurrent = s => new Date(s.start)<=now && now<new Date(s.end);
  const colors = slots.map(s=>{
    // Current slot: blue, kept out of the green→red price gradient so it stands out
    if (isCurrent(s)) return 'rgba(37,99,235,0.95)';
    return _priceColor(s.price_eur_kwh, b.mn, b.mx, 0.8);
  });
  // Marker outline on the current slot for extra emphasis
  const borderColors = slots.map(s=>isCurrent(s) ? '#1e3a8a' : 'rgba(0,0,0,0)');
  const borderWidths = slots.map(s=>isCurrent(s) ? 2 : 0);
  const ctx = document.getElementById('epexChart').getContext('2d');
  if (_epexChartInst) _epexChartInst.destroy();
  _epexChartInst = new Chart(ctx,{
    type:'bar',
    data:{labels,datasets:[{data:vals,backgroundColor:colors,borderColor:borderColors,borderWidth:borderWidths,borderRadius:2}]},
    options:{
      responsive:true,maintainAspectRatio:false,animation:{duration:500},
      plugins:{legend:{display:false},tooltip:{callbacks:{label:c=>' '+c.parsed.y.toFixed(4)+' €/kWh'}}},
      scales:{
        x:{ticks:{color:getComputedStyle(document.documentElement).getPropertyValue('--muted').trim()||'#6b7280',maxTicksLimit:10,font:{size:9}},grid:{display:false}},
        y:{ticks:{color:getComputedStyle(document.documentElement).getPropertyValue('--muted').trim()||'#6b7280',font:{size:9},callback:v=>v+' €/kWh'},grid:{color:getComputedStyle(document.documentElement).getPropertyValue('--border').trim()||'#e5e7eb'}}
      }
    }
  });
}

function renderSchedule(slots) {
  const tbody = document.getElementById('sched-body');
  if (!slots||!slots.length){tbody.innerHTML='<tr><td colspan="3" style="color:var(--muted);text-align:center;padding:.5rem">No data</td></tr>';return;}
  const now=new Date();
  const b=_priceBounds(slots);
  tbody.innerHTML=slots.map(s=>{
    const isCur=new Date(s.start)<=now&&now<new Date(s.end);
    const pct=b.mx>b.mn?Math.round((s.price_eur_kwh-b.mn)/(b.mx-b.mn)*100):50;
    const col=_priceColor(s.price_eur_kwh, b.mn, b.mx, 1);
    const t=new Date(s.start).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
    return '<tr class="'+(isCur?'cur':'')+'"><td>'+t+'</td><td>'+s.price_eur_kwh.toFixed(4)+'</td><td><div class="pbar" style="width:'+Math.max(4,pct)+'%;background:'+col+'"></div></td></tr>';
  }).join('');
  const cur=tbody.querySelector('tr.cur');
  if(cur) setTimeout(()=>cur.scrollIntoView({block:'nearest',behavior:'smooth'}),100);
}

setInterval(()=>{ if(_epexData) renderEpex(); }, 60*1000);
setInterval(loadEpex, 15*60*1000);

// ── 24h optimized battery plan (/api/forecast) ──
const PLAN_MAP = {charge:{cls:"green",label:t('act_charge')},discharge:{cls:"yellow",label:t('act_discharge')},standby:{cls:"blue",label:t('act_standby')},idle:{cls:"gray",label:t('act_idle')}};
let _forecastChartInst = null, _forecastData = null;
async function loadForecast() {
  try { _forecastData = await fetch(BASE+'/api/forecast').then(r=>r.json()); renderForecast(_forecastData); }
  catch(e) { console.error('Forecast:', e); }
}
function renderForecast(d) {
  const body = document.getElementById('plan-body');
  if (!body) return;
  const empty = document.getElementById('plan-empty');
  const wrap  = document.getElementById('plan-wrap');
  const status= document.getElementById('plan-status');
  const sched = (d && d.schedule) || [];
  if (!sched.length) {
    if (empty) empty.style.display = 'block';
    if (wrap)  wrap.style.display  = 'none';
    if (status) status.textContent = '';
    return;
  }
  if (empty) empty.style.display = 'none';
  if (wrap)  wrap.style.display  = '';
  const now = new Date();
  body.innerHTML = sched.map(function(s) {
    const isCur = new Date(s.hour) <= now && now < new Date(s.end || s.hour);
    const kw = s.battery_kw ? s.battery_kw.toFixed(2) : '';
    const price = s.buy_price != null ? s.buy_price.toFixed(4) : '--';
    return '<tr class="'+(isCur?'cur':'')+'"><td>'+s.hour_label+'</td>'
      +'<td>'+badge(s.battery_action, PLAN_MAP)+'</td>'
      +'<td>'+kw+'</td><td>'+price+'</td>'
      +'<td style="color:var(--muted);font-size:.7rem;max-width:160px;white-space:normal">'+(s.reason||'')+'</td></tr>';
  }).join('');
  if (status) {
    const bits = [];
    if (d.built_at) bits.push(t('updated')+' '+new Date(d.built_at).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}));
    bits.push(d.has_solar_forecast ? '☀ '+t('solar_fc_on') : t('solar_fc_off'));
    bits.push(d.has_history ? t('hist_ok') + (d.history_days ? ' (' + d.history_days + ' ' + t('days') + ')' : '') : t('hist_default'));
    const acc = d.consumption_accuracy;
    if (acc && acc.error_pct != null) bits.push(t('fc_error') + ' ' + acc.error_pct.toFixed(0) + ' %');
    if (d.summary && d.summary.priced_slots) bits.push('💶 ' + d.summary.planned_cost_eur.toFixed(2) + ' € (' + (d.summary.savings_eur >= 0 ? '−' : '+') + Math.abs(d.summary.savings_eur).toFixed(2) + ' € vs no battery)');
    status.textContent = '· ' + bits.join(' · ');
  }
  // Solar/consumption forecast chart
  const fcCtx = document.getElementById('forecastChart');
  if (fcCtx && typeof Chart !== 'undefined') {
    const flabels = sched.map(s=>s.hour_label);
    const fsolar  = sched.map(s=>+((s.solar_w||0)/1000).toFixed(3));
    const fconso  = sched.map(s=>+((s.consumption_w||0)/1000).toFixed(3));
    if (_forecastChartInst) _forecastChartInst.destroy();
    _forecastChartInst = new Chart(fcCtx.getContext('2d'), {
      type:'line',
      data:{labels:flabels,datasets:[
        {label:t('fc_solar'), data:fsolar, borderColor:'rgb(255,152,0)', backgroundColor:'rgba(255,152,0,0.15)', fill:true,  tension:0.4, pointRadius:0, borderWidth:1.5},
        {label:t('fc_conso'), data:fconso, borderColor:'rgb(120,120,120)', backgroundColor:'rgba(120,120,120,0.08)', fill:false, tension:0.4, pointRadius:0, borderWidth:1.5, borderDash:[5,3]},
      ]},
      options:{
        responsive:true, maintainAspectRatio:false, animation:{duration:400},
        plugins:{ legend:{labels:{font:{size:10},boxWidth:10,usePointStyle:true}},
                  tooltip:{mode:'index',intersect:false,callbacks:{label:c=>` ${c.dataset.label}: ${c.parsed.y.toFixed(2)} kW`}} },
        scales:{ x:{ticks:{maxTicksLimit:12,font:{size:9}},grid:{display:false}},
                 y:{beginAtZero:true,ticks:{font:{size:9},callback:v=>v+' kW'}} }
      }
    });
  }
  const fcCalib = document.getElementById('fc-calib');
  if (fcCalib) {
    const c = d.solar_calibration;
    let txt = (c && c.cells_learned > 0)
      ? '· ' + t('calib_home') + ' ×' + c.mean_factor + ' (' + c.cells_learned + ' ' + t('calib_cells') + ')'
      : '· ' + t('calib_learn');
    if (c && c.today_factor != null) txt += ' · ' + t('calib_today') + ' ×' + c.today_factor.toFixed(2);
    fcCalib.textContent = txt;
  }
  const cur = body.querySelector('tr.cur');
  if (cur) setTimeout(function(){ cur.scrollIntoView({block:'nearest'}); }, 100);
}
setInterval(function(){ if(document.getElementById('page-analysis').classList.contains('active')) loadForecast(); }, 5*60*1000);

// ── Analysis: Réel vs Prévisionnel ──
let _analysisDate = '', _comparisonChartInst = null;

async function loadAnalysisComparison() {
  const inp = document.getElementById('analysisDate');
  if (inp) { if (!inp.value) inp.value = _analysisDate || _isoDate(new Date()); _analysisDate = inp.value; }
  else if (!_analysisDate) _analysisDate = _isoDate(new Date());
  _updateLabel('analysisDateLabel', _analysisDate, 'hourly');
  const today = _isoDate(new Date());
  try {
    const hist = await fetch(BASE+'/api/energy/history?period=hourly&date='+_analysisDate).then(r=>r.json());
    // forecast only makes sense for today (it's always the current 24h plan)
    const fc = (_analysisDate === today && _forecastData) ? _forecastData : null;
    renderComparisonChart(hist, fc);
  } catch(e) { const el=document.getElementById('comparison-updated'); if(el) el.textContent=t('error'); }
}

function stepAnalysisDate(dir) {
  const inp = document.getElementById('analysisDate');
  const base = (inp && inp.value) ? new Date(inp.value+'T00:00:00') : new Date();
  base.setDate(base.getDate() + dir);
  _analysisDate = _isoDate(base);
  if (inp) inp.value = _analysisDate;
  loadAnalysisComparison();
}
function analysisToday(){ _analysisDate=_isoDate(new Date()); const inp=document.getElementById('analysisDate'); if(inp) inp.value=_analysisDate; _updateLabel('analysisDateLabel',_analysisDate,'hourly'); loadAnalysisComparison(); }

function renderComparisonChart(hist, fc) {
  const ctx = document.getElementById('comparisonChart');
  if (!ctx || typeof Chart === 'undefined') return;
  const items = (hist && hist.items) || [];
  const labels = items.map(i => i.label);
  const realSolar = items.map(i => +((i.kwh_solar||0)).toFixed(3));
  const realConso = items.map(i => +((i.kwh_house||0)).toFixed(3));

  const datasets = [];
  datasets.push({ label: t('real_solar'), data: realSolar, type:'bar', backgroundColor:'rgba(255,152,0,0.55)', borderRadius:2, yAxisID:'y', order:2 });
  datasets.push({ label: t('real_conso'), data: realConso, type:'bar', backgroundColor:'rgba(124,77,255,0.55)', borderRadius:2, yAxisID:'y', order:2 });

  if (fc && fc.schedule && fc.schedule.length) {
    // Build a map label→forecast for easy alignment
    const fcMap = {};
    for (const s of fc.schedule) fcMap[s.hour_label] = s;
    const fcSolar = labels.map(l => fcMap[l] ? +((fcMap[l].solar_w||0)/1000).toFixed(3) : null);
    const fcConso = labels.map(l => fcMap[l] ? +((fcMap[l].consumption_w||0)/1000).toFixed(3) : null);
    datasets.push({ label: t('fc_solar'), data: fcSolar, type:'line', borderColor:'rgba(255,152,0,1)', backgroundColor:'transparent', pointRadius:2, borderWidth:1.5, borderDash:[5,3], yAxisID:'y', order:1, spanGaps:true });
    datasets.push({ label: t('fc_conso'), data: fcConso, type:'line', borderColor:'rgba(124,77,255,1)', backgroundColor:'transparent', pointRadius:2, borderWidth:1.5, borderDash:[5,3], yAxisID:'y', order:1, spanGaps:true });
  }

  if (_comparisonChartInst) _comparisonChartInst.destroy();
  _comparisonChartInst = new Chart(ctx.getContext('2d'), {
    type: 'bar',
    data: { labels, datasets },
    options: {
      responsive:true, maintainAspectRatio:false, animation:{duration:400},
      plugins:{ legend:{display:true,labels:{font:{size:10},boxWidth:10,usePointStyle:true}},
                tooltip:{mode:'index',intersect:false,callbacks:{label:c=>` ${c.dataset.label}: ${Math.abs(c.parsed.y??0).toFixed(3)} kWh`}} },
      scales:{
        x:{ticks:{maxTicksLimit:12,font:{size:9}},grid:{display:false}},
        y:{beginAtZero:true,ticks:{font:{size:9},callback:v=>v.toFixed(2)+' kWh'}}
      }
    }
  });
  const el = document.getElementById('comparison-updated');
  if (el) {
    const isToday = _analysisDate === _isoDate(new Date());
    el.textContent = _analysisDate + (fc ? ' · ' + t('forecast_24h') : '') + (isToday && !fc ? ' · '+t('solar_fc_off') : '');
  }
}

// POWER HISTORY CHART
let _powerChart = null;

async function loadPowerChart() {
  try {
    const data = await fetch(BASE+'/api/power_history').then(r=>r.json());
    renderPowerChart(data.series || {});
  } catch(e) { console.error('Power chart:', e); }
}

// Align all series to common 5-min buckets so mode:'index' tooltip works correctly
function bucketSeries(rawSeries) {
  const BUCKET = 5 * 60 * 1000;
  const allTimes = new Set();
  for (const pts of Object.values(rawSeries)) {
    for (const p of pts) allTimes.add(Math.round(new Date(p[0]).getTime() / BUCKET) * BUCKET);
  }
  const times = [...allTimes].sort(function(a,b){return a-b;});
  const result = {};
  for (const role of Object.keys(rawSeries)) {
    const pts = rawSeries[role];
    const map = new Map();
    for (const p of pts) {
      const t = Math.round(new Date(p[0]).getTime() / BUCKET) * BUCKET;
      // average if multiple points fall in same bucket
      if (map.has(t)) map.set(t, (map.get(t) + p[1]) / 2);
      else map.set(t, p[1]);
    }
    result[role] = times.map(function(t) {
      return { x: t, y: map.has(t) ? +(map.get(t)/1000).toFixed(3) : null };
    });
  }
  return result;
}

function renderPowerChart(series) {
  const ctx = document.getElementById('power-chart');
  if (!ctx || typeof Chart === 'undefined') return;

  const now = Date.now();
  const midnight = new Date(); midnight.setHours(0,0,0,0);
  const t0 = midnight.getTime();

  const bucketed = bucketSeries(series);

  const COLORS = {
    solar:   { line:'rgb(255,152,0)',   fill:'rgba(255,152,0,0.15)'   },
    grid:    { line:'rgb(72,143,194)',  fill:'rgba(72,143,194,0.15)'  },
    battery: { line:'rgb(77,182,172)',  fill:'rgba(77,182,172,0.15)'  },
    house:   { line:'rgb(80,80,80)',    fill:'rgba(80,80,80,0.08)'    },
  };
  const LABELS = { solar:'Solar', grid:'Grid', battery:'Battery', house:'Consumption' };

  function toDataset(role) {
    const pts = bucketed[role];
    if (!pts || !pts.length) return null;
    const c = COLORS[role];
    // Battery: null means idle (unavailable sensor) → replace with 0 instead of interpolating
    const data = role === 'battery'
      ? pts.map(p => ({ x: p.x, y: p.y === null ? 0 : p.y }))
      : pts;
    return {
      label: LABELS[role],
      data,
      borderColor: c.line,
      backgroundColor: c.fill,
      fill: role !== 'house',
      tension: 0.4,
      spanGaps: role !== 'battery',
      borderWidth: role === 'house' ? 2 : 1.5,
      borderDash: role === 'house' ? [5,3] : [],
      pointRadius: 0,
    };
  }

  const datasets = ['solar','grid','battery','house'].map(toDataset).filter(Boolean);
  if (!datasets.length) return;

  if (_powerChart) _powerChart.destroy();
  _powerChart = new Chart(ctx, {
    type: 'line',
    data: { datasets },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      parsing: false, normalized: true,
      scales: {
        x: {
          type: 'linear', min: t0, max: now,
          ticks: { stepSize: 3600000, maxTicksLimit: 13,
            callback: function(v) { const d=new Date(v); return d.getHours()+':'+(d.getMinutes()<10?'0':'')+d.getMinutes(); }
          },
          grid: { color: 'rgba(128,128,128,0.1)' },
        },
        y: {
          grid: { color: 'rgba(128,128,128,0.1)' },
          ticks: { callback: function(v) { return v+' kW'; } },
        },
      },
      plugins: {
        legend: { labels: { boxWidth: 10, padding: 14, usePointStyle: true } },
        tooltip: {
          mode: 'index', intersect: false,
          filter: function(item) { return item.parsed.y != null; },
          callbacks: {
            title: function(items) {
              if (!items.length) return '';
              const d = new Date(items[0].parsed.x);
              return d.getHours()+':'+(d.getMinutes()<10?'0':'')+d.getMinutes();
            },
            label: function(c) {
              if (c.parsed.y == null) return null;
              return ' '+c.dataset.label+': '+c.parsed.y.toFixed(2)+' kW';
            },
          },
        },
      },
      interaction: { mode: 'index', intersect: false },
    },
  });
}

setInterval(loadPowerChart, 10 * 60 * 1000);

// ── Energy history (Consommation & Coût): ONE global period + date for both charts ──
let _histPreset = 'today', _histStart = null, _histEnd = null, _kwhChartInst = null, _priceChartInst = null;
let _calMonth = null, _calSelStart = null, _calSelEnd = null;
function _isoDate(d){ return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0'); }
function _parseISO(s){ return new Date(s+'T00:00:00'); }
function _addDays(d,n){ const x=new Date(d); x.setDate(x.getDate()+n); return x; }
function _startOfWeek(d){ const x=new Date(d); const wd=(x.getDay()+6)%7; x.setDate(x.getDate()-wd); x.setHours(0,0,0,0); return x; }  // Monday-based
function _startOfMonth(d){ return new Date(d.getFullYear(),d.getMonth(),1); }
function _endOfMonth(d){ return new Date(d.getFullYear(),d.getMonth()+1,0); }
function _startOfQuarter(d){ return new Date(d.getFullYear(),Math.floor(d.getMonth()/3)*3,1); }
function _endOfQuarter(d){ const s=_startOfQuarter(d); return new Date(s.getFullYear(),s.getMonth()+3,0); }
const HIST_PRESETS = [
  ['today','p_today'],['yesterday','p_yesterday'],['week','p_this_week'],['month','p_this_month'],
  ['quarter','p_this_quarter'],['year','p_this_year'],['last7','p_last7'],['last30','p_last30'],
  ['last365','p_last365'],['last12m','p_last12m']
];
function _presetRange(key){
  const today=new Date(); today.setHours(0,0,0,0);
  switch(key){
    case 'today':     return [today, today];
    case 'yesterday': { const y=_addDays(today,-1); return [y,y]; }
    case 'week':      return [_startOfWeek(today), _addDays(_startOfWeek(today),6)];
    case 'month':     return [_startOfMonth(today), _endOfMonth(today)];
    case 'quarter':   return [_startOfQuarter(today), _endOfQuarter(today)];
    case 'year':      return [new Date(today.getFullYear(),0,1), new Date(today.getFullYear(),11,31)];
    case 'last7':     return [_addDays(today,-6), today];
    case 'last30':    return [_addDays(today,-29), today];
    case 'last365':   return [_addDays(today,-364), today];
    case 'last12m':   return [new Date(today.getFullYear(),today.getMonth()-11,1), today];
    default:          return [today, today];
  }
}
function _fmtRangeLabel(s,e){
  const loc=(LANG==='fr'?'fr-FR':undefined);
  const full={day:'numeric',month:'short',year:'numeric'}, noYear={day:'numeric',month:'short'};
  if (_isoDate(s)===_isoDate(e)) return s.toLocaleDateString(loc,full);
  const sameYear = s.getFullYear()===e.getFullYear();
  return s.toLocaleDateString(loc, sameYear?noYear:full)+' – '+e.toLocaleDateString(loc,full);
}
// HA-style centred period label, adapted to the active aggregation level.
function _fmtPeriodLabel(dateStr, period){
  const d = new Date((dateStr||_isoDate(new Date()))+'T00:00:00');
  const loc = (LANG==='fr'?'fr-FR':undefined);
  if (period==='monthly') return String(d.getFullYear());
  if (period==='daily')   return d.toLocaleDateString(loc,{month:'short',year:'numeric'});
  return d.toLocaleDateString(loc,{day:'numeric',month:'short',year:'numeric'});
}
function _updateLabel(id, dateStr, period){ const el=document.getElementById(id); if(el) el.textContent=_fmtPeriodLabel(dateStr,period); }
async function loadEnergyHistory() {
  if (!_histStart || !_histEnd) { const r=_presetRange(_histPreset); _histStart=r[0]; _histEnd=r[1]; }
  const lbl=document.getElementById('histRangeLabel'); if(lbl) lbl.textContent=_fmtRangeLabel(_histStart,_histEnd);
  try {
    const data = await fetch(BASE+'/api/energy/history?start='+_isoDate(_histStart)+'&end='+_isoDate(_histEnd)).then(r=>r.json());
    renderKwhChart(data); renderPriceChart(data); renderConsumptionTotals(data.totals || {});
  } catch(e) { const el=document.getElementById('kwh-updated'); if(el) el.textContent=t('error'); }
}
function histToday(){ _histPreset='today'; const r=_presetRange('today'); _histStart=r[0]; _histEnd=r[1]; loadEnergyHistory(); }
function renderConsumptionTotals(tt) {
  const kwh = v => (v != null ? (+v).toFixed(2) : '--') + ' kWh';
  const set = (id, txt) => { const el = document.getElementById(id); if (el) el.textContent = txt; };
  set('cs-grid',        '↓ ' + kwh(tt.kwh_in));            // imported
  set('cs-grid-sub',    '↑ ' + kwh(tt.kwh_out));           // exported
  set('cs-house',       kwh(tt.kwh_house));
  set('cs-solar',       kwh(tt.kwh_solar));
  set('cs-battery',     '↓ ' + kwh(tt.kwh_bat_charge));    // charged
  set('cs-battery-sub', '↑ ' + kwh(tt.kwh_bat_discharge)); // discharged
  const eur = v => (v != null ? (+v).toFixed(2) : '--') + ' €';
  set('cs-revenue', eur(tt.revenue));
  set('cs-cost',    eur(tt.cost));
  // Net result from the user's point of view: positive = you earn, negative = you pay.
  const net = tt.net_cost != null ? -tt.net_cost : null;   // net_cost = cost - revenue
  const sign = v => v > 0 ? '+' : (v < 0 ? '-' : '');
  set('cs-net', (net != null ? sign(net) + Math.abs(net).toFixed(2) : '--') + ' €');
  const netEl = document.getElementById('cs-net');
  if (netEl && net != null) netEl.style.color = net >= 0 ? '#10b981' : '#ef4444';
  set('cs-net-sub', net != null && net >= 0 ? t('cs_net_credit') : t('cs_net_sub'));
}
function stepHist(dir) {
  if (!_histStart || !_histEnd) { const r=_presetRange(_histPreset); _histStart=r[0]; _histEnd=r[1]; }
  const span = Math.round((_histEnd - _histStart)/86400000) + 1;   // days in the current range
  _histStart = _addDays(_histStart, dir*span);
  _histEnd   = _addDays(_histEnd,   dir*span);
  _histPreset = null;   // shifted off the preset window
  loadEnergyHistory();
}
// ── HA-style period popover (presets + calendar range picker) ──
function openHistPicker(){
  if (!_histStart || !_histEnd) { const r=_presetRange(_histPreset||'today'); _histStart=r[0]; _histEnd=r[1]; }
  _calSelStart = new Date(_histStart); _calSelEnd = new Date(_histEnd);
  _calMonth = _startOfMonth(_histEnd);
  renderPresets(); renderCal();
  document.getElementById('histOverlay').classList.add('open');
}
function closeHistPicker(){ document.getElementById('histOverlay').classList.remove('open'); }
function renderPresets(){
  const wrap=document.getElementById('histPresets'); if(!wrap) return;
  wrap.innerHTML=HIST_PRESETS.map(p=>'<button class="hist-preset'+(_histPreset===p[0]?' active':'')+'" onclick="applyPreset(\\''+p[0]+'\\')">'+t(p[1])+'</button>').join('');
}
function applyPreset(key){
  _histPreset=key; const r=_presetRange(key); _histStart=r[0]; _histEnd=r[1];
  closeHistPicker(); loadEnergyHistory();
}
function calStep(dir){ _calMonth=new Date(_calMonth.getFullYear(), _calMonth.getMonth()+dir, 1); renderCal(); }
function renderCal(){
  const loc=(LANG==='fr'?'fr-FR':undefined);
  document.getElementById('calTitle').textContent=_calMonth.toLocaleDateString(loc,{month:'long',year:'numeric'});
  const dow=(LANG==='fr'?['L','M','M','J','V','S','D']:['M','T','W','T','F','S','S']);
  let html=dow.map(d=>'<div class="cal-dow">'+d+'</div>').join('');
  const first=_startOfMonth(_calMonth);
  const gridStart=_addDays(first, -((first.getDay()+6)%7));   // back to Monday
  const t0=_calSelStart?_calSelStart.getTime():null, t1=_calSelEnd?_calSelEnd.getTime():null;
  for(let i=0;i<42;i++){
    const d=_addDays(gridStart,i); const td=d.getTime();
    let cls='cal-day'+(d.getMonth()===_calMonth.getMonth()?'':' muted');
    if(t0!=null && t1!=null){
      if(t0===t1 && td===t0) cls+=' single';
      else if(td===t0) cls+=' range-start';
      else if(td===t1) cls+=' range-end';
      else if(td>t0 && td<t1) cls+=' in-range';
    } else if(t0!=null && td===t0) cls+=' single';
    html+='<button class="'+cls+'" onclick="calPick(\\''+_isoDate(d)+'\\')">'+d.getDate()+'</button>';
  }
  document.getElementById('calGrid').innerHTML=html;
}
function calPick(iso){
  const d=_parseISO(iso);
  if(!_calSelStart || _calSelEnd){ _calSelStart=d; _calSelEnd=null; }   // start a new range
  else if(d < _calSelStart){ _calSelEnd=_calSelStart; _calSelStart=d; }
  else { _calSelEnd=d; }
  renderCal();
}
function selectHistRange(){
  if(_calSelStart){ _histStart=_calSelStart; _histEnd=_calSelEnd||_calSelStart; _histPreset=null; }
  closeHistPicker(); loadEnergyHistory();
}
function renderKwhChart(data) {
  if (!data || !data.items) return;
  const labels   = data.items.map(i=>i.label);
  const house    = data.items.map(i=>+(i.kwh_house||0).toFixed(3));
  const imported = data.items.map(i=>+(i.kwh_in||0).toFixed(3));
  const exported = data.items.map(i=>+(i.kwh_out||0).toFixed(3));
  const hasHouse = house.some(v=>v>0);
  // Stack the consumption breakdown above the axis: part covered by own solar
  // (consumption minus grid import) + grid import. Export is drawn below zero.
  const selfSolar = house.map((h,i)=>+Math.max(0, h - imported[i]).toFixed(3));
  const negExport = exported.map(v=>+(-v).toFixed(3));
  const ctx = document.getElementById('kwhChart').getContext('2d');
  if (_kwhChartInst) _kwhChartInst.destroy();
  const datasets = hasHouse
    ? [
        { label:t('self_solar'), data:selfSolar, backgroundColor:'rgba(245,158,11,0.8)', borderRadius:2, stack:'e' },
        { label:t('imported'),   data:imported,  backgroundColor:'rgba(124,77,255,0.7)', borderRadius:2, stack:'e' },
        { label:t('exported'),   data:negExport, backgroundColor:'rgba(16,185,129,0.7)', borderRadius:2, stack:'e' },
      ]
    : [
        { label:t('imported'), data:imported,  backgroundColor:'rgba(124,77,255,0.75)', borderRadius:2, stack:'e' },
        { label:t('exported'), data:negExport,  backgroundColor:'rgba(16,185,129,0.75)', borderRadius:2, stack:'e' },
      ];
  _kwhChartInst = new Chart(ctx, {
    type:'bar', data:{labels,datasets},
    options:{
      responsive:true, maintainAspectRatio:false, animation:{duration:400},
      plugins:{ legend:{display:true,labels:{font:{size:10}}},
                tooltip:{callbacks:{label:c=>` ${c.dataset.label}: ${Math.abs(c.parsed.y).toFixed(3)} kWh`}} },
      scales:{
        x:{stacked:true,ticks:{maxTicksLimit:12,font:{size:9}},grid:{display:false}},
        y:{stacked:true,ticks:{font:{size:9},callback:v=>v.toFixed(2)+' kWh'}}
      }
    }
  });
  const el = document.getElementById('kwh-updated');
  if (el) { const tot=data.totals; el.textContent=data.items.length+' '+t('bars')+' · '+(tot.kwh_house>0?tot.kwh_house.toFixed(2)+' kWh':tot.kwh_in.toFixed(2)+' kWh'); }
}

// ── Prix payé (rendered together with the kWh chart by loadEnergyHistory) ──
function renderPriceChart(data) {
  if (!data || !data.items) return;
  const labels   = data.items.map(i=>i.label);
  const costs    = data.items.map(i=>+(i.cost||0).toFixed(4));
  const revenues = data.items.map(i=>+(i.revenue||0).toFixed(4));
  const negCosts = costs.map(v=>+(-v).toFixed(4));   // cost drawn below the axis
  // Net per bar (revenue − cost): positive = earned, negative = paid. Sits at the
  // top of each stacked bar (revenue + (−cost)) on the same € scale.
  const netLine  = data.items.map((it,i)=>+(revenues[i]-costs[i]).toFixed(4));
  const ctx = document.getElementById('priceChart').getContext('2d');
  if (_priceChartInst) _priceChartInst.destroy();
  _priceChartInst = new Chart(ctx, {
    type:'bar',
    data:{labels,datasets:[
      {type:'bar',  label:t('revenue'), data:revenues, backgroundColor:'rgba(16,185,129,0.75)', borderRadius:2, stack:'p', order:2},
      {type:'bar',  label:t('cost'),    data:negCosts, backgroundColor:'rgba(239,68,68,0.75)',  borderRadius:2, stack:'p', order:2},
      {type:'line', label:t('net'),     data:netLine,  borderColor:'#3b82f6', backgroundColor:'#3b82f6', borderWidth:2, pointRadius:2, pointHoverRadius:4, tension:0.3, order:0, stack:'net', fill:false},
    ]},
    options:{
      responsive:true, maintainAspectRatio:false, animation:{duration:400},
      plugins:{ legend:{display:true,labels:{font:{size:10}}},
                tooltip:{callbacks:{label:c=>` ${c.dataset.label}: ${(c.dataset.type==='line'?c.parsed.y:Math.abs(c.parsed.y)).toFixed(4)} €`}} },
      scales:{
        x:{stacked:true,ticks:{maxTicksLimit:12,font:{size:9}},grid:{display:false}},
        y:{stacked:true,ticks:{font:{size:9},callback:v=>v.toFixed(3)+' €'}}
      }
    }
  });
  const el = document.getElementById('price-updated');
  if (el) { const ng=data.totals.net_cost!=null?-data.totals.net_cost:0; el.textContent=data.items.length+' '+t('bars')+' · '+t('net')+' '+(ng>=0?'+':'-')+Math.abs(ng).toFixed(2)+' €'; }
}
setInterval(()=>{ if(document.getElementById('page-consumption').classList.contains('active')) loadEnergyHistory(); }, 60000);

// Initial route from the URL hash (so a refresh restores the current tab).
applyI18n();
function _savedTab(){ try { return localStorage.getItem("ha_ems_tab") || ""; } catch (e) { return ""; } }
showPage((location.hash || "").replace("#", "") || _savedTab() || "live");
</script>
</body>
</html>
"""
