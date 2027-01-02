"""
HA REST API client.

Inside a HA add-on, the Supervisor injects:
  - SUPERVISOR_TOKEN  : long-lived token for the HA API
  - The HA API is reachable at http://supervisor/core/api
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

_LOGGER = logging.getLogger(__name__)

HA_API = "http://supervisor/core/api"
_ON_STATES = {"on", "true", "yes", "connected", "plugged", "plugged_in", "charging", "home"}
_UNPLUGGED_STATES = {"off", "false", "no", "disconnected", "unplugged", "not_connected",
                     "not_plugged", "not_plugged_in", "car_not_connected"}


def _headers() -> dict:
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


async def get_state(entity_id: str) -> Optional[dict]:
    """Return the state dict for an entity, or None if unavailable."""
    url = f"{HA_API}/states/{entity_id}"
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(url, headers=_headers())
            if r.status_code == 200:
                return r.json()
            _LOGGER.warning("get_state %s -> %s", entity_id, r.status_code)
    except Exception as exc:
        _LOGGER.error("get_state %s error: %s", entity_id, exc)
    return None


async def get_float(entity_id: str, default: float = 0.0, unit_hint: str = "") -> float:
    """Return the numeric state of an entity.

    Automatically converts kW → W when the sensor's unit_of_measurement is 'kW'
    and unit_hint is 'W' (or unit_hint is empty, which is the default for power sensors).
    """
    if not entity_id:
        return default
    data = await get_state(entity_id)
    if data is None:
        return default
    try:
        value = float(data["state"])
        uom = (data.get("attributes") or {}).get("unit_of_measurement", "")
        if uom == "kW" and unit_hint != "kW":
            value *= 1000.0
        return value
    except (KeyError, ValueError, TypeError):
        return default


async def get_bool(entity_id: str) -> bool:
    """Return True if entity state is 'on'."""
    if not entity_id:
        return False
    data = await get_state(entity_id)
    if data is None:
        return False
    # Switches say "on"; plug/connection sensors of car and charger
    # integrations often say "plugged", "connected", "true"...
    return str(data.get("state", "")).lower() in _ON_STATES


async def get_plug(entity_id: str) -> Optional[bool]:
    """Plugged (True), unplugged (False), or None when the state says neither
    (unavailable, or a charger status such as "awaiting_start")."""
    data = await get_state(entity_id)
    state = str((data or {}).get("state", "")).strip().lower().replace(" ", "_")
    if state in _ON_STATES:
        return True
    return False if state in _UNPLUGGED_STATES else None


async def call_service(domain: str, service: str, data: dict) -> bool:
    """Call a HA service. Returns True on success."""
    url = f"{HA_API}/services/{domain}/{service}"
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.post(url, headers=_headers(), json=data)
            return r.status_code in (200, 201)
    except Exception as exc:
        _LOGGER.error("call_service %s.%s error: %s", domain, service, exc)
        return False


async def render_template(template: str) -> Optional[str]:
    """Render a Jinja template in HA. Returns None on error."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{HA_API}/template", headers=_headers(),
                                  json={"template": template})
            if r.status_code == 200:
                return r.text
            _LOGGER.warning("render_template -> %s", r.status_code)
    except Exception as exc:
        _LOGGER.error("render_template error: %s", exc)
    return None


async def set_entity_state(entity_id: str, state: str, attributes: dict = None) -> bool:
    """
    Create or update a virtual sensor state in HA.
    These show up as regular entities and can be used in Lovelace.
    """
    url = f"{HA_API}/states/{entity_id}"
    payload: dict[str, Any] = {"state": state}
    if attributes:
        payload["attributes"] = attributes
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.post(url, headers=_headers(), json=payload)
            return r.status_code in (200, 201)
    except Exception as exc:
        _LOGGER.error("set_entity_state %s error: %s", entity_id, exc)
        return False


async def turn_on(entity_id: str) -> bool:
    return await call_service("homeassistant", "turn_on", {"entity_id": entity_id})


async def turn_off(entity_id: str) -> bool:
    return await call_service("homeassistant", "turn_off", {"entity_id": entity_id})


async def get_history(entity_id: str, start, end) -> list:
    """Return the recorder state history of one entity between start and end.

    Uses /api/history/period with minimal_response: the first state carries
    full attributes (unit), the others only state + last_changed.
    Returns [] when unavailable (recorder purged, entity unknown, error).
    """
    if not entity_id:
        return []
    url = f"{HA_API}/history/period/{start.isoformat()}"
    params = {
        "filter_entity_id": entity_id,
        "end_time": end.isoformat(),
        "minimal_response": "true",
        "significant_changes_only": "false",
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.get(url, headers=_headers(), params=params)
            if r.status_code != 200:
                _LOGGER.warning("get_history %s -> %s", entity_id, r.status_code)
                return []
            data = r.json()
            return data[0] if data else []
    except Exception as exc:
        _LOGGER.error("get_history %s error: %s", entity_id, exc)
        return []


HA_WS = "ws://supervisor/core/websocket"


async def get_hourly_statistics(statistic_id: str, start, end) -> list:
    """Hourly mean statistics (long-term, kept forever by HA's recorder).

    Only available over the WebSocket API. Values are converted to W by HA.
    Returns [(hour_start: aware datetime, mean_w: float)], or [] when the
    sensor has no statistics (no state_class) or HA cannot be reached.
    """
    if not statistic_id:
        return []
    try:
        import websockets   # imported lazily: only needed for this call
    except ImportError:
        _LOGGER.warning("websockets not installed — long-term statistics unavailable")
        return []
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    try:
        async with websockets.connect(HA_WS, max_size=None, open_timeout=10) as ws:
            await ws.recv()                                  # auth_required
            await ws.send(json.dumps({"type": "auth", "access_token": token}))
            if json.loads(await ws.recv()).get("type") != "auth_ok":
                _LOGGER.warning("statistics: websocket auth failed")
                return []
            await ws.send(json.dumps({
                "id": 1,
                "type": "recorder/statistics_during_period",
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
                "statistic_ids": [statistic_id],
                "period": "hour",
                "types": ["mean"],
                "units": {"power": "W"},
            }))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=60))
                if msg.get("id") == 1:
                    break
        if not msg.get("success"):
            _LOGGER.warning("statistics %s: %s", statistic_id, msg.get("error"))
            return []
        rows = (msg.get("result") or {}).get(statistic_id, [])
    except Exception as exc:
        _LOGGER.error("statistics %s error: %s", statistic_id, exc)
        return []
    out = []
    for r in rows:
        mean, st = r.get("mean"), r.get("start")
        if mean is None or st is None:
            continue
        try:
            if isinstance(st, (int, float)):        # ms epoch (HA ≥ 2023.3)
                t = datetime.fromtimestamp(st / 1000.0, tz=timezone.utc)
            else:
                t = datetime.fromisoformat(str(st).replace("Z", "+00:00"))
            out.append((t, float(mean)))
        except (ValueError, TypeError):
            continue
    return out
