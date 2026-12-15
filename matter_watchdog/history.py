"""Append-only JSON-lines history of thermostat readings and settings, with size-based rotation.

One JSON object per line: {"ts": ISO 8601 with UTC offset, "node_id", "name", "metric", "value"}.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 10_000_000
DEFAULT_BACKUPS = 5


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    timestamp: datetime  # timezone-aware
    node_id: int
    name: str
    metric: str  # temperature | heating_setpoint | system_mode | heating_demand
    value: float | int


class HistoryStore(Protocol):
    def record(self, entry: HistoryEntry) -> None: ...


class JsonlHistory:
    """`history.jsonl` plus rotated `history.1.jsonl` (newest) ... `history.N.jsonl` (oldest).

    When the file reaches `max_bytes` it is rotated; at most `backups` rotated files
    are kept, older data is dropped. `max_bytes` of None/0 disables rotation.
    """

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int | None = DEFAULT_MAX_BYTES,
        backups: int = DEFAULT_BACKUPS,
    ) -> None:
        self._path = path
        self._max_bytes = max_bytes or None
        self._backups = backups

    def record(self, entry: HistoryEntry) -> None:
        line = json.dumps(
            {
                "ts": entry.timestamp.isoformat(timespec="seconds"),
                "node_id": entry.node_id,
                "name": entry.name,
                "metric": entry.metric,
                "value": entry.value,
            }
        )
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed()
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as e:  # never let logging history take the watchdog down
            log.error("Could not write history to %s: %s", self._path, e)

    def read(
        self,
        *,
        node_id: int | None = None,
        metric: str | None = None,
        since: datetime | None = None,
    ) -> Iterator[HistoryEntry]:
        """Entries oldest first, across the current file and all rotated ones."""
        for path in self._files_oldest_first():
            try:
                fh = path.open(encoding="utf-8")
            except FileNotFoundError:
                continue
            with fh:
                for line in fh:
                    entry = self._parse(line)
                    if entry is None:
                        continue  # malformed/partial line
                    if node_id is not None and entry.node_id != node_id:
                        continue
                    if metric is not None and entry.metric != metric:
                        continue
                    if since is not None and entry.timestamp < since:
                        continue
                    yield entry

    @staticmethod
    def _parse(line: str) -> HistoryEntry | None:
        try:
            raw = json.loads(line)
            return HistoryEntry(
                datetime.fromisoformat(raw["ts"]),
                int(raw["node_id"]),
                str(raw["name"]),
                str(raw["metric"]),
                raw["value"],
            )
        except (ValueError, KeyError, TypeError):
            return None

    # -- rotation ------------------------------------------------------------

    def _backup(self, index: int) -> Path:
        return self._path.with_name(f"{self._path.stem}.{index}{self._path.suffix}")

    def _files_oldest_first(self) -> list[Path]:
        stem, suffix = self._path.stem, self._path.suffix
        numbered = []
        for candidate in self._path.parent.glob(f"{stem}.*{suffix}"):
            middle = candidate.name[len(stem) + 1 : len(candidate.name) - len(suffix)]
            if middle.isdigit():
                numbered.append((int(middle), candidate))
        numbered.sort(reverse=True)  # highest number = oldest
        return [path for _, path in numbered] + [self._path]

    def _rotate_if_needed(self) -> None:
        if self._max_bytes is None:
            return
        try:
            if self._path.stat().st_size < self._max_bytes:
                return
        except FileNotFoundError:
            return
        if self._backups <= 0:
            self._path.unlink()
            return
        for index in range(self._backups, 0, -1):  # .N is overwritten, everything shifts up
            source = self._path if index == 1 else self._backup(index - 1)
            if source.exists():
                os.replace(source, self._backup(index))
