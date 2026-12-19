"""Who changed it? The rules' own commands are noted here *before* they are sent; when the device then
reports the new value, the change is recognised as the daemon's own (`source="rule"`) instead of somebody
at the dial, the plug's button or the app (`source="external"`).

The match is by device, field and (where known) value, within a short time window, so a manual change right
after a rule write is still told apart as long as the value differs.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

DEFAULT_TTL = 15.0  # seconds a device may take to report back


class WriteLedger:
    def __init__(self, now: Callable[[], datetime] = datetime.now) -> None:
        self._now = now
        # (kind, node, field) -> [(expires, value or None = any, tolerance, consumed_by_first_match)]
        self._open: dict[tuple[str, int, str], list[tuple[datetime, Any, float, bool]]] = {}

    def expect(
        self,
        kind: str,
        node_id: int,
        fields: Iterable[str],
        value: Any = None,
        *,
        tolerance: float = 0.0,
        ttl: float = DEFAULT_TTL,
    ) -> None:
        """A command is about to be sent that will change `fields` (to `value`, or to anything if None)."""
        expires = self._now() + timedelta(seconds=ttl)
        for field in fields:
            self._open.setdefault((kind, node_id, field), []).append((expires, value, tolerance, value is not None))

    def consume(self, kind: str, node_id: int, field: str, new: Any) -> bool:
        """True if a reported change is explained by a command of ours."""
        entries = self._open.get((kind, node_id, field))
        if not entries:
            return False
        now = self._now()
        live = [e for e in entries if e[0] > now]
        matched = None
        for entry in live:
            _, value, tolerance, _ = entry
            if value is None or _close(value, new, tolerance):
                matched = entry
                break
        if matched is not None and matched[3]:
            live.remove(matched)  # a value-exact expectation explains one report only
        if live:
            self._open[(kind, node_id, field)] = live
        else:
            self._open.pop((kind, node_id, field), None)
        return matched is not None


def _close(expected: Any, actual: Any, tolerance: float) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected == actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(expected - actual) <= tolerance
    return bool(expected == actual)
