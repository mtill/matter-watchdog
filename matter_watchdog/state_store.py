"""Remembers what a window-open handler changed, so it can be undone afterwards.

* `SetpointMemory` - each thermostat's setpoint from before a window lowered it.
* `PlugStateMemory` - which plugs were on before a window switched them off.

Both are persisted to one small JSON file (a section each) so the values survive a daemon restart
while a window is open. With `path=None` they are kept in memory only.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_SETPOINTS = "previous_setpoints"
_PLUG_STATES = "previous_plug_states"


class StateFile:
    """The JSON file shared by all memories; every memory owns one top-level section."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._raw: dict[str, Any] = {}
        self._load()

    def section(self, name: str) -> dict[str, Any]:
        section = self._raw.get(name)
        return section if isinstance(section, dict) else {}

    def update(self, name: str, values: dict[str, Any]) -> None:
        self._raw[name] = values
        self._save()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.error("Ignoring unreadable state file %s: %s", self._path, e)
            return
        if isinstance(raw, dict):
            self._raw = raw
        else:
            log.error("Ignoring unreadable state file %s: not a JSON object", self._path)

    def _save(self) -> None:
        if self._path is None:
            return
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._raw, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)  # atomic
        except OSError as e:
            log.error("Could not write state file %s: %s", self._path, e)


def _as_store(store: StateFile | Path | None) -> StateFile:
    return store if isinstance(store, StateFile) else StateFile(store)


class SetpointMemory:
    def __init__(self, store: StateFile | Path | None = None) -> None:
        self._store = _as_store(store)
        self._data: dict[int, float] = {}
        for key, value in self._store.section(_SETPOINTS).items():
            try:
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    self._data[int(key)] = float(value)
            except ValueError:
                log.error("Ignoring invalid saved setpoint entry %r.", key)

    def get(self, node_id: int) -> float | None:
        return self._data.get(node_id)

    def set(self, node_id: int, celsius: float) -> None:
        self._data[node_id] = celsius
        self._save()

    def clear(self, node_id: int) -> None:
        if self._data.pop(node_id, None) is not None:
            self._save()

    def _save(self) -> None:
        self._store.update(_SETPOINTS, {str(k): v for k, v in self._data.items()})


class PlugStateMemory:
    """Plugs that were switched on before a window switched them off (and so are to be switched on again)."""

    def __init__(self, store: StateFile | Path | None = None) -> None:
        self._store = _as_store(store)
        self._was_on: set[int] = set()
        for key, value in self._store.section(_PLUG_STATES).items():
            try:
                if value is True:
                    self._was_on.add(int(key))
            except ValueError:
                log.error("Ignoring invalid saved plug entry %r.", key)

    def was_on(self, node_id: int) -> bool:
        return node_id in self._was_on

    def remember_on(self, node_id: int) -> None:
        self._was_on.add(node_id)
        self._save()

    def clear(self, node_id: int) -> None:
        if node_id in self._was_on:
            self._was_on.discard(node_id)
            self._save()

    def _save(self) -> None:
        self._store.update(_PLUG_STATES, {str(k): True for k in sorted(self._was_on)})
