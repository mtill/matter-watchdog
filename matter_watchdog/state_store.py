"""Remembers each thermostat's setpoint from before a window lowered it.

Persisted to a small JSON file so the value survives a daemon restart while a
window is open. With `path=None` it is kept in memory only.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)


class SetpointMemory:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._data: dict[int, float] = {}
        self._load()

    def get(self, node_id: int) -> float | None:
        return self._data.get(node_id)

    def set(self, node_id: int, celsius: float) -> None:
        self._data[node_id] = celsius
        self._save()

    def clear(self, node_id: int) -> None:
        if self._data.pop(node_id, None) is not None:
            self._save()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            for key, value in raw["previous_setpoints"].items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    self._data[int(key)] = float(value)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.error("Ignoring unreadable state file %s: %s", self._path, e)

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {"previous_setpoints": {str(k): v for k, v in self._data.items()}}
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)  # atomic
        except OSError as e:
            log.error("Could not write state file %s: %s", self._path, e)
