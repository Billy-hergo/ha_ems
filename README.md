# HA EMS — Home Energy Management System

A Home Assistant add-on that optimizes solar self-consumption, battery cycling, and EV charging using a rule-based engine and real-time EPEX SPOT day-ahead prices. Everything is configured from a built-in ingress dashboard — no YAML required.

![Version](https://img.shields.io/badge/version-0.10.0-blue) ![HA](https://img.shields.io/badge/Home%20Assistant-add--on-41BDF5)

---

## Features

- **24h cost optimizer** — plans the next 24 hours at 15-minute resolution using solar production forecasts (Forecast.Solar API), historical consumption patterns, and EPEX day-ahead prices. Dynamic programming finds the cheapest battery plan, accounting for round-trip losses and battery wear; in AUTO mode the battery follows the plan, with reactive rules only as a fallback
- **Rule-based optimizer** — decides every N seconds whether to charge/discharge the battery and charge EVs, based on solar production, grid state, tariff, and battery SOC
- **EPEX SPOT prices** — fetches day-ahead prices from the ENTSO-E Transparency Platform; supports 15 European bidding zones
- **Effective tariff formula** — models your real electricity bill as `a × EPEX + b` separately for consumption and injection (covers grid fees, taxes, supplier margin)
- **Interactive dashboard** — live energy flow diagram with animated SVG paths, EPEX bar chart with cheap/expensive zones, decision cards
- **Searchable sensor picker** — comboboxes filtered by unit (W/kW for power, % for SOC, €/kWh for tariff, `switch.*` for switches)
- **Settings persistence** — all configuration is saved to `/data/settings.json` and survives add-on updates
- **Multi-EV support** — configure multiple vehicles, each with its own charger switch, SOC sensor, target SOC, departure time, and charge power; the optimizer decides each independently
- **Virtual HA sensors** — exposes EMS mode, battery decision, per-EV decisions, solar surplus, and reasoning as standard HA entities

---

## Installation

1. In Home Assistant, go to **Settings → Add-ons → Add-on Store** and click the three-dot menu → **Repositories**
2. Add `https://github.com/Billy-hergo/ha_ems`
3. Find **Home Energy Management System** in the store and click **Install**
4. Go to the add-on's **Configuration** tab and set your EPEX token and zone (see [EPEX Setup](#epex-setup))
5. Start the add-on and open the **EMS** panel in the sidebar

---

## Architecture

```
ha_ems/
├── config.yaml          # Add-on manifest (version, arch, ingress, options schema)
├── Dockerfile
├── run.sh
└── app/
    ├── main.py          # FastAPI app + full dashboard HTML/CSS/JS (single file)
    ├── optimizer.py     # Stateful rule-based decision engine (hysteresis, look-ahead, urgency)
    ├── scheduler.py     # 24h cost optimizer (dynamic programming, 15-min slots)
    ├── forecast.py      # Forecast.Solar API client + consumption history buffer
    ├── energy_html.py   # Energy tab HTML (flow diagram, EPEX chart, 24h plan)
    ├── settings.py      # Settings dataclass, load/save from /data/
    ├── epex.py          # ENTSO-E API client + XML parser
    ├── ha_client.py     # HA REST API client (get_state, set_entity_state, turn_on/off)
    └── requirements.txt
```

The add-on is a FastAPI app served via HA ingress. The entire frontend is a single-page HTML string embedded in `main.py` — no build step, no separate static files.

**Data flow:**
```
HA sensors → ha_client → run_optimizer() → EmsOptimizer.decide() → HA switches + virtual sensors
                                  ↓
                           _last_state dict → /api/state → dashboard JS
```

---

## Configuration

Only two fields live in the HA **Configuration** tab (because they're needed at startup before the dashboard is reachable):

| Field | Description |
|-------|-------------|
| `epex_token` | ENTSO-E API security token |
| `epex_zone` | Bidding zone short code (e.g. `BE`, `FR`, `DE-LU`) |

All other settings are configured in the dashboard **Settings** tab and persisted to `/data/settings.json`.

### EPEX Setup

1. Register at [transparency.entsoe.eu](https://transparency.entsoe.eu) (free)
2. In your account, go to **My Account Settings → Security Token → Generate a new token**
3. Paste the token into the add-on Configuration tab
4. Set your bidding zone:

| Code | Zone | Code | Zone |
|------|------|------|------|
| `BE` | Belgium | `NL` | Netherlands |
| `FR` | France | `AT` | Austria |
| `DE-LU` | Germany/Luxembourg | `CH` | Switzerland |
| `ES` | Spain | `DK1` | Denmark West |
| `PT` | Portugal | `DK2` | Denmark East |
| `IT-N` | Italy North | `SE3` | Sweden 3 |
| `NO2` | Norway 2 | `FI` | Finland |
| `PL` | Poland | `CZ` | Czech Republic |

---

## Dashboard

The EMS panel has three tabs.

### Dashboard tab

Live cards updated every 5 seconds:

| Card | Description |
|------|-------------|
| Solar surplus | Estimated excess solar production (W) |
| Battery SOC | Current state of charge (%) |
| EV SOC (per vehicle) | One card per configured EV, showing SOC and connection state |
| Buy price | Effective consumption price (€/kWh) after `ax+b` formula; sub-label shows sell price |

**Energy flow diagram** — animated power flow diagram (visible in the Energy tab). Only active flows are shown; inactive paths are hidden. Dot direction indicates flow direction:

- 🟠 Solar → Home (orange): shows when solar > 50 W
- 🟠 Solar → Grid / export (orange): shows when grid < −50 W (exporting)
- 🔵 Grid → Home (blue): shows when grid > 50 W (importing)
- 🟢 Battery → Home (teal): shows when battery is discharging
- 🟢 Battery → Grid (teal): shows when battery is discharging and grid is exporting

**Decisions:**

| Card | Values |
|------|--------|
| Battery decision | charge / discharge / standby / idle |
| EV decision (per vehicle) | charge / pause — one badge per configured vehicle |
| Reason | Plain-text explanation of the current decision |

**Mode selector** — switches between AUTO / ECO / CHEAP / MANUAL / OFF.

### Energy tab

Live stat cards at the top (Solar, Grid, Home, Battery) update every 10 seconds alongside the Dashboard.

The animated **energy flow diagram** and **power history chart** sit side by side below the cards:

- The flow diagram shows only active paths (inactive ones are hidden); PV export to grid is orange, grid import to home is blue, battery flows are teal.
- The power chart plots Solar, Grid, Battery, and Consumption in kW since midnight. Curves are smoothed; all series share common 5-minute buckets so the hover tooltip always shows all four values.

**EPEX SPOT prices:**

- **Day-ahead price chart** — bar chart of today's and tomorrow's hourly prices, colour-coded green/yellow/red relative to today's range; current slot highlighted; refreshes every 15 minutes
- **Price pills** — current, next slot, today min and max
- **Hour schedule table** — scrollable list of all slots with a progress bar; auto-scrolls to the current hour

### Settings tab

Settings are organized in groups with a pencil icon (✎) to open each group for editing. Changes are saved to `/data/settings.json` immediately and survive updates.

#### Power Sensors

All sensors filtered to units W or kW.

| Field | Description |
|-------|-------------|
| Solar production | Power sensor for PV output (W) |
| Grid power | Power sensor for grid exchange (W); positive = import, negative = export |
| House consumption | Optional; if absent, estimated as solar − grid |
| Battery power | Power sensor for battery exchange (W); positive = charging, negative = discharging |

#### Battery

| Field | Default | Description |
|-------|---------|-------------|
| SOC sensor | — | Battery state of charge (%) |
| Charge switch | — | Switch to activate charging |
| Discharge switch | — | Switch to activate discharging |
| Standby switch | — | Switch for standby/hold mode |
| Max charge power | 3000 W | Power cap when charging |
| Max discharge power | 3000 W | Power cap when discharging |
| Min SOC | 10% | Never discharge below this |
| Max SOC | 95% | Never charge above this |
| ↳ follow entity (each of the 4 above) | — | Optional `sensor` / `number` / `input_number` (e.g. your inverter's own limits). When set and available, it replaces the fixed value; if it becomes unavailable, the fixed value is used. Power in W, kW or A |
| Battery voltage | 51.2 V | Only used to convert limits given in A into W |

The effective values are shown in the Battery card (🔗 = read from an entity) and re-read every cycle; when they change, the 24 h plan is rebuilt immediately.

#### EV Fleet

You can configure any number of vehicles. Each vehicle has its own card in the Settings tab with the following fields:

| Field | Default | Description |
|-------|---------|-------------|
| Name | EV | Display name for this vehicle (e.g. "Skoda Enyaq") |
| Charger switch | — | Switch to start/stop charging |
| SOC sensor | — | EV state of charge (%) — needed to plan the charge; an unavailable value is treated as unknown, never as 0 % |
| Charging power sensor | — | **Recommended.** Power drawn by the charger (W/kW). Used to remove the car from the house load (no on/off flapping on solar, clean consumption history) and to detect that the car is plugged in |
| Plugged-in sensor | — | Optional binary sensor (`on` / `plugged` / `connected`…). Without it, the car counts as plugged when it draws power, or when its SOC is below target. **Needed** to leave the charger enabled while no car is plugged in |
| Target SOC from the car | — | **Recommended.** The car's own charge limit (`sensor` / `number`, %). Followed live; its last known value is kept while the car is unreachable |
| Departure time from the car | — | Optional. The car's own departure time (`sensor` / `time` / `input_datetime`; a time, or a date and time). Only the time of day is used: the car is made ready for the next time that hour comes |
| Fixed target | 80% | Used only when the entity above is not set, or never gave a value |
| Ready by (time) | 07:00 | Time the car must be ready. Used when no departure entity is set (many cars do not expose one), or when it never gave a value |
| Max charge power | 7400 W | EV charger power limit |
| Min charge power | 1400 W | Lowest power the charger runs at (≈ 6 A single-phase); solar charging starts only when the surplus covers it |
| Capacity | 40 kWh | Battery capacity — used to compute the energy needed and urgency |

Use the **+ Add vehicle** button to add more EVs, and **✕** to remove one. Click **Save fleet** to persist the list.

How each EV is decided (AUTO mode), in priority order:

1. **Not plugged in** (reported by the plugged-in sensor) → nothing to pause: the charger switch is left **on**, so the charger is never locked. When a car is plugged in, the rules below apply from the next cycle
   **Target reached** → pause
2. **Urgent** — departure is close and the remaining time barely covers the charge → charge
3. **Planned slot** — the energy needed to reach the target is placed on the **cheapest 15-minute slots before departure**; solar that the battery plan would export counts at the sell price, so sunny hours are used when the car is home. If the prices up to departure are not published yet (before ~13:00 for tomorrow morning), it waits for them
4. **Solar surplus** (computed without the car's own consumption) ≥ the charger's minimum power → charge; keeps charging while the surplus covers half of it
5. Otherwise pause (the old 21:00 → departure window is only used when no plan is possible)

Each start/stop is kept for at least 5 minutes, the charger switch is only commanded when it must change, and the home battery is held (not discharged) while a car charges from the grid. The reason for each decision is shown on the vehicle card and in the `reason` attribute of `sensor.ha_ems_ev_<name>_decision`.

**Migration from < 0.5.5:** if you had a single EV configured, it is automatically converted to a one-entry fleet on the first boot after the upgrade.

#### Forecast & Panel

Required for the 24h cost optimizer to produce a solar-aware schedule. Leave `Panel power` at 0 to disable solar forecasting (the optimizer will still use EPEX prices + consumption history).

| Field | Default | Description |
|-------|---------|-------------|
| Latitude | 0.0 | Decimal latitude of the installation |
| Longitude | 0.0 | Decimal longitude of the installation |
| Panel power | 0 kWp | Peak DC power of the PV system |
| Panel tilt | 35° | Tilt angle: 0 = horizontal, 90 = vertical |
| Panel azimuth | 0° | Azimuth from south: 0 = south, −90 = east, 90 = west |
| Battery capacity | 10 kWh | Usable battery capacity (needed for the 24h schedule) |
| Round-trip efficiency | 85 % | Share of each stored kWh you get back; grid charging is only planned when the price spread covers this loss |
| Battery wear cost | 0.02 €/kWh | Cost charged per kWh discharged, so the battery is not cycled for tiny price differences (0 = ignore wear) |
| Battery may export to grid | No | When *Yes*, the plan may discharge the battery into the grid when the sell price is worth it |

Solar forecasts are fetched from [Forecast.Solar](https://forecast.solar) (free public API, no account needed). The forecast is refreshed every 2 hours during daylight; the schedule itself is rebuilt every 15 minutes.

#### Tariff & Optimizer

| Field | Default | Description |
|-------|---------|-------------|
| Price sensor | — | Optional static price sensor (EUR/kWh); overridden by live EPEX when configured |
| Cheap threshold | 0.10 €/kWh | Effective consumption price below which grid charging is triggered |
| Expensive threshold | 0.25 €/kWh | Effective consumption price above which battery discharge is triggered |
| Cheap hysteresis | 0.01 €/kWh | Dead-band above cheap threshold before stopping cheap-mode charging (avoids oscillation) |
| Expensive hysteresis | 0.01 €/kWh | Dead-band below expensive threshold before stopping discharge (avoids oscillation) |
| Look-ahead slots | 4 | Number of cheapest remaining EPEX slots per day to charge in, even if price is above cheap threshold (fallback rules only) |
| Update interval | 60 s | How often the optimizer runs |
| **Consumption a** | 1.0 | EPEX multiplier for the price you pay when buying from the grid |
| **Consumption b** | 0.0 €/kWh | Fixed offset for the price you pay (grid fees, taxes, margin) |
| **Injection a** | 1.0 | EPEX multiplier for the price you receive when selling to the grid |
| **Injection b** | 0.0 €/kWh | Fixed offset for the price you receive |

**Effective price formula:**
```
Buy price  = tariff_a_consumption × EPEX_raw + tariff_b_consumption
Sell price = tariff_a_injection   × EPEX_raw + tariff_b_injection
```

Example for a Belgian Fluvius dynamic contract (approximate):
- Consumption: `a = 1.0`, `b = 0.07` (distribution + taxes ≈ 7 c€/kWh)
- Injection: `a = 1.0`, `b = -0.02` (EPEX minus prosumer fee)

---

## Optimizer Modes

### AUTO (default)

Rule priority order, evaluated each cycle:

1. **Battery below min SOC** → force charge from grid, pause all EVs
2. **EV urgency** → if an EV must charge now to reach its target SOC before departure (based on SOC gap, capacity, and max charge power), charge it immediately regardless of tariff
3. **24h optimized plan** → when a plan covers the current 15-minute slot, it is the **only** source of battery decisions:
   - `charge` → charge (grid charge only if the plan needs grid power; a planned *solar* charge never forces grid charging when a cloud passes)
   - `discharge` → discharge to cover the home (or export, if allowed)
   - `standby` → hold the charge for pricier slots later (needs the *Standby switch*; without it the inverter's own self-consumption logic applies)
   - `idle` → nothing to do
   - Real-time guards: SOC limits always win, and an **unplanned** solar surplus is always stored
4. *Fallback, only when no plan is available* (no EPEX prices yet, planner not run): cheap tariff / look-ahead slot → grid charge; solar surplus → charge; expensive tariff → discharge; EV overnight window; otherwise idle

#### How the plan is computed

The plan is rebuilt every 15 minutes from the real battery SOC (receding horizon, so forecast errors are corrected at each slot). It covers the next 24 h in 15-minute slots, up to the last known EPEX price.

The home-load forecast comes from your own history. At start-up (and whenever the house power sensor changes) the add-on imports up to 13 months of Home Assistant **long-term statistics** (hourly means the recorder keeps forever for sensors with a `state_class`), plus the last 10 days of detailed history. Each past day then votes for the forecast of the same hour, weighted by how similar it is to the day being forecast:

- **recency** — last week matters more than last month;
- **habits** — same weekday first, then the same kind of day (workday / Saturday / Sunday or **public holiday**, for BE, FR, NL and DE);
- **season** — from one year back, days at the same time of year (heating, heat pump, lighting).

The forecast is the weighted **median** of those votes, so one unusual day does not skew it.

The forecast keeps getting better on its own:

- **Nightly self-tuning** — every night it forecasts each of the last 28 days using only the data recorded before that day, compares with what really happened, and keeps the weighting of recency / habits / season that predicts *your* house best. The resulting error is shown under the plan and in `/api/forecast` (`consumption_accuracy`).
- **Intra-day correction** — if the last 3 hours ran above or below forecast (guests, home office, away), the next hours follow, fading out over ~4 hours. A flat 500 W is used only when no history exists at all.

For every slot the optimizer knows the forecast home load, the (house-calibrated) solar forecast and the effective buy/sell prices (`a × EPEX + b`). **Dynamic programming** over the stored energy finds the battery trajectory with the lowest total grid cost, where:

- charging stores `√efficiency` of each kWh, discharging delivers `√efficiency` of it (round-trip = the configured efficiency);
- each discharged kWh costs the configured wear cost;
- energy left in the battery at the end of the horizon is valued at the cheapest price of the horizon, so the plan neither hoards energy nor fills the battery from the grid for nothing;
- unless export is allowed, the battery can only cover the home load.

This is exact up to the SOC discretisation (200 levels) and runs in well under a second on a Raspberry Pi, without any numerical library. The plan table shows the expected cost and the saving compared with the same day without a battery.

### ECO

Maximises self-consumption, ignores tariff:
- Solar surplus → charge battery, then all connected EVs
- Grid import + battery above min SOC → discharge battery
- Otherwise → idle

### CHEAP

Only acts on tariff:
- Effective buy price ≤ cheap threshold → charge battery and all connected EVs from grid
- Otherwise → idle

### MANUAL

No automatic actions: the EMS sends **no command** to the battery switches (charge / discharge / standby) or the EV charger switches. You control them yourself from HA or your own automations, and they keep the state you set.

Everything else keeps running: readings, energy accounting, forecasts and the 24h plan, and the `sensor.ha_ems_*` sensors are still updated each cycle (battery decision `idle`, reason *Manual mode — EMS not controlling the battery or EV chargers*; solar surplus is still computed).

### OFF

The optimizer makes no decision and, as in MANUAL, **no switch command is sent**: all switches remain in their last state. The sensors are still updated (battery decision `idle`, reason *EMS is off*, solar surplus `0`).

---

## Virtual HA Sensors

The add-on creates these entities on each optimizer cycle. They are available in Lovelace, automations, and the HA energy dashboard.

| Entity | Type | Description |
|--------|------|-------------|
| `sensor.ha_ems_mode` | sensor | Current EMS mode |
| `sensor.ha_ems_battery_decision` | sensor | charge / discharge / standby / idle |
| `sensor.ha_ems_ev_{name}_decision` | sensor | charge / pause — one per vehicle (name is lowercased, spaces→underscores) |
| `sensor.ha_ems_solar_surplus` | sensor (W) | Estimated excess solar available |
| `sensor.ha_ems_reason` | sensor | Human-readable explanation of last decision |
| `sensor.ha_ems_epex_price` | sensor (€/kWh) | Current EPEX slot price with today/tomorrow statistics |

---

## Settings Persistence

Settings are stored in two files under `/data/` (the add-on's persistent volume — survives updates):

| File | Written by | Contains |
|------|-----------|---------|
| `/data/options.json` | Home Assistant | `epex_token`, `epex_zone` |
| `/data/settings.json` | EMS dashboard (on Save) | All other settings |

On startup, the add-on loads both files and immediately writes `/data/settings.json` with the merged result. This means **settings are safe from the first boot** onward.

> **After installing for the first time or upgrading from < 0.5.0:** enter your sensors in the Settings tab and click Save once. They will persist through all future updates.

---

## API Endpoints

The add-on exposes a small REST API on its ingress port (used by the dashboard):

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/state` | Current optimizer state (power readings, decisions, prices) |
| GET | `/api/settings` | All settings as JSON |
| POST | `/api/settings` | Update one or more settings |
| POST | `/api/mode` | Change optimizer mode |
| GET | `/api/epex` | Latest EPEX price data (prices_today, prices_tomorrow, stats) |
| GET | `/api/entities` | All HA entities (used to populate sensor picker) |
| GET | `/api/forecast` | 24h battery plan (per 15-min slot: action, power, planned SOC, grid exchange, cost; forecasts; prices) plus an expected cost / saving summary |

---

## Development

The add-on targets `aarch64`, `amd64`, `armhf`, and `armv7`.

To test locally, point `HA_API` in `ha_client.py` at a real HA instance and set `SUPERVISOR_TOKEN` in your environment. The FastAPI app can be run directly with `uvicorn app.main:app`.

Settings during local development are read from `/data/options.json` and `/data/settings.json` — create these files with your test values.
