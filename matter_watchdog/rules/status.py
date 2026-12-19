"""What `rules status` shows: a snapshot of devices, arbiters and what the rules report about themselves.

`StatusWriter` keeps the snapshot file up to date without wearing out an SD card: it is rewritten only when
something changed (the timestamp does not count) and otherwise once per `HEARTBEAT`, which is what lets
`rules status` tell a stopped daemon from a quiet one.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .engine import RuleEngine

log = logging.getLogger(__name__)

CHECK_INTERVAL = 15.0  # seconds between looks at the state
HEARTBEAT = 60.0  # at least one write per minute, changed or not


def build_status(engine: RuleEngine) -> dict[str, Any]:
    cfg = engine.config
    devices: dict[str, Any] = {}
    for node_id, t in cfg.thermostats.items():
        h = engine.thermostat(node_id)
        devices[str(node_id)] = {
            "kind": "thermostat", "name": t.name, "temperature": h.temperature, "setpoint": h.setpoint,
            "mode": h.mode, "demand": h.heating_demand, "available": engine.is_available(node_id),
        }  # fmt: skip
    for node_id, light in cfg.lights.items():
        lh = engine.light(node_id)
        devices[str(node_id)] = {
            "kind": "light", "name": light.name, "on": lh.is_on, "brightness": lh.brightness,
            "kelvin": lh.kelvin, "available": engine.is_available(node_id),
        }  # fmt: skip
    for node_id, plug in cfg.plugs.items():
        ph = engine.plug(node_id)
        devices[str(node_id)] = {
            "kind": "plug", "name": plug.name, "on": ph.is_on, "power_w": ph.power_w,
            "available": engine.is_available(node_id),
        }  # fmt: skip
    for node_id, sensor in cfg.sensors.items():
        devices[str(node_id)] = {
            "kind": "sensor", "name": sensor.name, "open": engine.is_open(node_id),
            "available": engine.is_available(node_id),
        }  # fmt: skip
    rules: dict[str, Any] = {}
    for rule, providers in engine.reports.items():
        merged: dict[str, Any] = {}
        for provider in providers:
            try:
                merged.update(provider())
            except Exception:
                log.exception("status provider of %s failed", rule)
        rules[rule] = merged
    return {
        "time": engine.now().isoformat(timespec="seconds"),
        "connected": engine.connected,
        "devices": devices,
        "arbiters": {f"{kind}-{node}": arb.status() for (kind, node), arb in engine.arbiters.items()},
        "rules": rules,
    }


class StatusWriter:
    def __init__(self, engine: RuleEngine) -> None:
        self._engine = engine
        self._last_body: str | None = None
        self._last_write: datetime | None = None

    def write(self, *, force: bool = False) -> bool:
        """Write the snapshot if it changed (or `force`, or the heartbeat is due). True if the file was written."""
        engine = self._engine
        path = engine.config.status_file
        if path is None:
            return False
        data = build_status(engine)
        body = json.dumps({k: v for k, v in data.items() if k != "time"}, sort_keys=True, default=str)
        now = engine.now()
        due = self._last_write is None or (now - self._last_write).total_seconds() >= HEARTBEAT
        if not (force or due or body != self._last_body):
            return False
        tmp = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
            tmp.replace(path)
        except (OSError, TypeError, ValueError) as e:
            log.error("Could not write the status file %s: %s", path, e)
            return False
        self._last_body, self._last_write = body, now
        return True

    async def run(self) -> None:
        while True:
            self.write()
            await self._engine.sleep(CHECK_INTERVAL)
