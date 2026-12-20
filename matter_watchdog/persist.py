"""The two files the daemon keeps: persistent rule state (JSON) and the history (JSON lines)."""

import json
import logging
import os
from collections.abc import Callable, Iterator, MutableMapping
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

log = logging.getLogger("matter_watchdog")


class State:
    """One JSON file; every user (a rule file, the arbiters) owns a top-level section. `path=None`: memory only."""

    def __init__(self, path: Path | None = None) -> None:
        self.path, self.data = path, {}
        try:
            loaded = json.loads(path.read_text("utf-8")) if path else {}
            self.data = loaded if isinstance(loaded, dict) else {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.error("Ignoring unreadable state file %s: %s", path, e)

    def section(self, name: str) -> "Section":
        return Section(self, self.data.setdefault(name, {}))

    def save(self) -> None:
        if self.path is None:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self.data, indent=2), "utf-8")
            os.replace(tmp, self.path)  # atomic
        except OSError as e:
            log.error("Could not write the state file %s: %s", self.path, e)


class Section(MutableMapping[str, Any]):
    """A dict (JSON values) that saves the file on every change - changes are rare and a crash must not lose them."""

    def __init__(self, state: State, data: dict[str, Any]) -> None:
        self._state, self._data = state, data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._data[key] = value
        self._state.save()

    def __delitem__(self, key: str) -> None:
        del self._data[key]
        self._state.save()

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


class History:
    """Appends one JSON object per line - what changed and what the rules did about it - and rotates at `max_bytes`
    (the previous file is kept as `<name>.1`). The file stays open: one small write per record, easy on SD cards."""

    def __init__(self, path: Path | None, now: Callable[[], datetime] = datetime.now, max_bytes: int = 2_000_000) -> None:
        self.path, self.now, self.max_bytes = path, now, max_bytes
        self._fh: TextIO | None = None
        self._size = 0

    def record(self, type_: str, **data: Any) -> None:
        """Never raises: a full disk must not stop the heating rules."""
        if self.path is None:
            return
        line = json.dumps({"t": self.now().isoformat(timespec="seconds"), "type": type_, **data}, default=str) + "\n"
        try:
            if self._fh is None or self._size + len(line) > self.max_bytes:
                self._open()
            assert self._fh is not None
            self._fh.write(line)
            self._size += len(line.encode())
        except OSError as e:
            log.error("Cannot write the history file %s: %s", self.path, e)
            self.close()

    def _open(self) -> None:
        assert self.path is not None
        self.close()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._size = self.path.stat().st_size if self.path.exists() else 0
        if self._size > self.max_bytes:
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            self._size = 0
        self._fh = self.path.open("a", encoding="utf-8", buffering=1)

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def read_history(path: Path) -> Iterator[dict[str, Any]]:
    """Records oldest first (including the rotated file); damaged lines are skipped."""
    for file in (path.with_name(path.name + ".1"), path):
        try:
            lines = file.read_text("utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                yield json.loads(line)
            except ValueError:
                continue
