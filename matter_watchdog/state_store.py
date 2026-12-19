"""The small JSON file behind the rules' persistent `w.state` (survives daemon restarts).

With `path=None` it is kept in memory only. Each user owns one top-level section.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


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
