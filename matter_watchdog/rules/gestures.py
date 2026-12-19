"""Remote button events -> gestures (single / double / triple / long / release / scroll).

The decoding is the part of a remote that is easy to get wrong, so it is shared: a rule only says
what a gesture *does*. Works for the BILRESA scroll wheel (per channel: two scroll endpoints and a
press endpoint) and for plain press buttons (e.g. the two-button BILRESA).

Scroll wheel: the first notch is an InitialPress, further notches arrive as MultiPressOngoing with a
running count, MultiPressComplete reports the total. Every notch is delivered exactly once.
Press button: MultiPressComplete carries the press count (1-3); a LongPress is delivered at once,
`release` follows when the button is let go (the MultiPressComplete after a long press is dropped).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..protocol import (
    INITIAL_PRESS,
    LONG_PRESS,
    LONG_RELEASE,
    MULTI_PRESS_COMPLETE,
    MULTI_PRESS_ONGOING,
    SwitchEvent,
)

MAX_NOTCHES_PER_EVENT = 18  # the wheel's MultiPressMax
_PRESS_KINDS = {1: "single", 2: "double", 3: "triple"}


@dataclass(frozen=True, slots=True)
class Gesture:
    node_id: int
    endpoint: int
    kind: str  # "single" | "double" | "triple" | "long" | "release" | "scroll"
    notches: int = 0  # scroll only: > 0 = up, < 0 = down (as many notches as arrived)

    @property
    def is_scroll(self) -> bool:
        return self.kind == "scroll"


class GestureDecoder:
    """Stateful decoder for one button (`press`) and/or one scroll wheel (`up`, `down`)."""

    def __init__(self, *, press: int | None = None, up: int | None = None, down: int | None = None) -> None:
        if press is None and up is None and down is None:
            raise ValueError("a gesture decoder needs a press endpoint and/or scroll endpoints")
        self.press, self.up, self.down = press, up, down
        self._counted: dict[int, int] = {}  # per scroll endpoint: notches already delivered in this scroll
        self._long_seen = False

    @property
    def endpoints(self) -> frozenset[int]:
        return frozenset(e for e in (self.press, self.up, self.down) if e is not None)

    def feed(self, event: SwitchEvent) -> list[Gesture]:
        if event.endpoint == self.press:
            return self._press(event)
        if event.endpoint in (self.up, self.down):
            return self._scroll(event, +1 if event.endpoint == self.up else -1)
        return []

    def _scroll(self, event: SwitchEvent, direction: int) -> list[Gesture]:
        counted = self._counted.get(event.endpoint, 0)
        if event.event == INITIAL_PRESS:  # a new scroll starts: this is its first notch
            notches, self._counted[event.endpoint] = 1, 1
        elif event.event == MULTI_PRESS_ONGOING and event.count is not None:
            notches = max(0, event.count - counted)
            self._counted[event.endpoint] = max(counted, event.count)
        elif event.event == MULTI_PRESS_COMPLETE and event.count is not None:
            notches = max(0, event.count - counted)  # what the ongoing events did not report
            self._counted[event.endpoint] = 0
        else:
            return []
        notches = min(notches, MAX_NOTCHES_PER_EVENT)
        return [Gesture(event.node_id, event.endpoint, "scroll", direction * notches)] if notches else []

    def _press(self, event: SwitchEvent) -> list[Gesture]:
        if event.event == INITIAL_PRESS:
            self._long_seen = False
        elif event.event == LONG_PRESS:
            self._long_seen = True
            return [Gesture(event.node_id, event.endpoint, "long")]
        elif event.event == LONG_RELEASE:
            return [Gesture(event.node_id, event.endpoint, "release")]
        elif event.event == MULTI_PRESS_COMPLETE and event.count is not None:
            if self._long_seen:  # the long press was already delivered
                self._long_seen = False
                return []
            if kind := _PRESS_KINDS.get(event.count):
                return [Gesture(event.node_id, event.endpoint, kind)]
        return []
