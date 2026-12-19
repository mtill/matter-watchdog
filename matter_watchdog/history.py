"""The history log: one JSON object per line - what changed on the devices and what the rules did about it.

    {"t": "2026-12-19T14:10:03", "type": "change", "device": "Living room", "node": 21, "field": "heating_setpoint",
     "old": 21.0, "new": 5.5, "source": "rule"}
    {"t": "2026-12-19T14:10:02", "type": "arbiter", "device": "thermostat-21", "event": "write", "value": 5.5, "by": "window"}

It answers "why did the heating drop at 14:10?" (`matter-watchdog rules history`). The file is rotated
once it grows past `max_bytes` (the previous one is kept as `<name>.1`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

log = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 2_000_000


class History:
    """Appends JSON lines. The file stays open (line-buffered) and its size is counted, so a record costs one
    small write - no open/stat per record, which matters on an SD card."""

    def __init__(self, path: Path | None, now: Callable[[], datetime] = datetime.now, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        self._path, self._now, self._max = path, now, max_bytes
        self._fh: TextIO | None = None
        self._size = 0
        self._warned = False

    @property
    def enabled(self) -> bool:
        return self._path is not None

    def record(self, type_: str, **data: Any) -> None:
        """Append one record. Never raises: a full disk must not stop the heating rules."""
        if self._path is None:
            return
        line = json.dumps({"t": self._now().isoformat(timespec="seconds"), "type": type_, **data}, default=str) + "\n"
        try:
            if self._fh is None or self._size + len(line) > self._max:
                self._open()
            assert self._fh is not None
            self._fh.write(line)
            self._size += len(line.encode("utf-8"))
        except OSError as e:
            self._close()
            if not self._warned:
                self._warned = True
                log.error("Cannot write the history file %s: %s", self._path, e)

    def close(self) -> None:
        self._close()

    def _open(self) -> None:
        """(Re)open for appending; a file that has grown past the limit becomes `<name>.1` first."""
        assert self._path is not None
        self._close()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            size = self._path.stat().st_size
        except FileNotFoundError:
            size = 0
        if size >= self._max:
            os.replace(self._path, self._path.with_name(self._path.name + ".1"))
            size = 0
        self._fh = self._path.open("a", encoding="utf-8", buffering=1)
        self._size = size

    def _close(self) -> None:
        if self._fh is not None:
            with contextlib.suppress(OSError):
                self._fh.close()
            self._fh = None


def read_history(path: Path) -> Iterator[dict[str, Any]]:
    """Records oldest first (the rotated file first). Unreadable lines are skipped."""
    for candidate in (path.with_name(path.name + ".1"), path):
        try:
            with candidate.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        yield record
        except FileNotFoundError:
            continue


def format_record(record: dict[str, Any]) -> str:
    """One readable line for `rules history`."""
    rest = {k: v for k, v in record.items() if k not in ("t", "type")}
    device = rest.pop("device", None) or rest.pop("name", None)
    node = rest.pop("node", None)
    who = f"{device} ({node})" if device and node is not None else str(device or node or "")
    detail = " ".join(f"{k}={v}" for k, v in rest.items() if v is not None)
    return f"{str(record.get('t', '?')).replace('T', ' ')}  {record.get('type', '?'):<16} {who:<24} {detail}".rstrip()
