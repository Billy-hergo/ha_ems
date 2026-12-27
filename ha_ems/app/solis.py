"""Keep a Solis forced charge / discharge alive (solis_modbus integration).

The inverter drops a remote-control command (register 43135) by itself after
its "RC Timeout" (43282, 5 minutes by default). Turning the switch on again
does not help: solis_modbus skips the write when its cached value is already
the wanted one. So the register is rewritten through the integration's
write service shortly before the timeout runs out.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Optional

from . import ha_client

_LOGGER = logging.getLogger(__name__)

RC_FORCE_REGISTER = 43135
RC_MODES = {"rc force battery charge": 1, "rc force battery discharge": 2}
# Enabling through the switch makes some firmwares fall back to 5 minutes
# whatever 43282 says, so a longer setting is never trusted.
DEFAULT_TIMEOUT_S = 300.0
MARGIN_S = 60.0

_ENTITIES_TEMPLATE = """{% set ns = namespace(r=[]) %}
{%- for e in integration_entities('solis_modbus') -%}
{%- set ns.r = ns.r + [[e, state_attr(e, 'friendly_name') or '', states(e)]] -%}
{%- endfor -%}{{ ns.r | tojson }}"""


def _is(name: str, entity_id: str, friendly: str) -> bool:
    return name in friendly.lower() or entity_id.endswith(name.replace(" ", "_"))


class KeepAlive:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._switch = ""
        self._armed_at: Optional[float] = None   # last write that (re)started the timeout
        self._timeout_s = DEFAULT_TIMEOUT_S
        self._warned = False

    def reset(self) -> None:
        """No forced mode wanted any more."""
        self._switch, self._armed_at = "", None

    async def started(self, switch: str) -> None:
        """The switch was off and has just been turned on: the timeout starts now."""
        self._switch, self._armed_at = switch, self._clock()
        await self._register_value(switch)       # learn a timeout shorter than 5 min

    async def refresh(self, switch: str, cycle_s: float) -> bool:
        """Rewrite the register if the timeout could expire before the next cycle."""
        if switch != self._switch:
            self._switch, self._armed_at = switch, None   # e.g. add-on restarted
        if (self._armed_at is not None and
                self._clock() - self._armed_at + cycle_s + MARGIN_S < self._timeout_s):
            return False

        value = await self._register_value(switch)
        if value is None:
            self._armed_at = self._clock()       # not concerned: look again later
            return False
        if not await ha_client.call_service("solis_modbus", "solis_write_holding_register",
                                            {"address": RC_FORCE_REGISTER, "value": value}):
            _LOGGER.warning("Solis RC keep-alive failed — retrying next cycle")
            return False
        self._armed_at = self._clock()
        _LOGGER.info("Solis RC keep-alive: register %d = %d", RC_FORCE_REGISTER, value)
        return True

    async def _register_value(self, switch: str) -> Optional[int]:
        """43135 value of this switch, or None when it must not be written."""
        try:
            rows = json.loads(await ha_client.render_template(_ENTITIES_TEMPLATE) or "[]")
        except ValueError:
            rows = []
        value = None
        for eid, friendly, _ in rows:
            if eid == switch:
                value = next((v for n, v in RC_MODES.items() if _is(n, eid, friendly)), None)
        if value is None:
            return None
        # Without a host the service writes to every inverter: only safe with one.
        name = next(n for n, v in RC_MODES.items() if v == value)
        if sum(e.startswith("switch.") and _is(name, e, f) for e, f, _ in rows) > 1:
            if not self._warned:
                _LOGGER.warning("Several Solis inverters found — RC keep-alive disabled")
                self._warned = True
            return None
        self._timeout_s = DEFAULT_TIMEOUT_S
        for eid, friendly, state in rows:
            if _is("rc timeout", eid, friendly):
                try:
                    minutes = float(state)
                except ValueError:
                    continue
                if minutes >= 1:
                    self._timeout_s = min(self._timeout_s, minutes * 60)
        return value
