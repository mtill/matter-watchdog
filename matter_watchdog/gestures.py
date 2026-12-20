"""Raw Generic Switch events -> gestures (single / double / triple / long / release / scroll).

Decoding a remote is easy to get wrong, so it is shared: a rule only says what a gesture *does*.
* press button: MultiPressComplete carries the press count (1-3); a long press is delivered at once and
  `release` follows when the button is let go (the MultiPressComplete after a long press is dropped).
* scroll wheel: the first notch is an InitialPress, further notches arrive as MultiPressOngoing with a running
  count, MultiPressComplete reports the total. Every notch is delivered exactly once.
"""

from dataclasses import dataclass

from .wire import Button

INITIAL_PRESS, LONG_PRESS, LONG_RELEASE, MULTI_PRESS_ONGOING, MULTI_PRESS_COMPLETE = 1, 2, 4, 5, 6
MAX_NOTCHES = 18  # the wheel's MultiPressMax
PRESS_KINDS = {1: "single", 2: "double", 3: "triple"}


@dataclass(frozen=True, slots=True)
class Gesture:
    node: int
    ep: int
    kind: str  # "single" | "double" | "triple" | "long" | "release" | "scroll"
    notches: int = 0  # scroll only: > 0 up, < 0 down

    @property
    def node_id(self) -> int:
        return self.node


class GestureDecoder:
    """Stateful decoder for one press button (`press`) and/or one scroll wheel (`up`, `down` endpoints)."""

    def __init__(self, press: int | None = None, up: int | None = None, down: int | None = None) -> None:
        if press is None and up is None and down is None:
            raise ValueError("a gesture needs a press endpoint and/or scroll endpoints")
        self.press, self.up, self.down = press, up, down
        self.endpoints = frozenset(e for e in (press, up, down) if e is not None)
        self._counted: dict[int, int] = {}  # per scroll endpoint: notches already delivered in this scroll
        self._long = False

    def feed(self, b: Button) -> list[Gesture]:
        if b.ep == self.press:
            return self._press(b)
        return self._scroll(b, 1 if b.ep == self.up else -1) if b.ep in (self.up, self.down) else []

    def _scroll(self, b: Button, direction: int) -> list[Gesture]:
        done = self._counted.get(b.ep, 0)
        if b.event == INITIAL_PRESS:  # a new scroll starts: this is its first notch
            notches, self._counted[b.ep] = 1, 1
        elif b.event in (MULTI_PRESS_ONGOING, MULTI_PRESS_COMPLETE) and b.count is not None:
            notches = max(0, b.count - done)
            self._counted[b.ep] = max(done, b.count) if b.event == MULTI_PRESS_ONGOING else 0
        else:
            return []
        notches = min(notches, MAX_NOTCHES)
        return [Gesture(b.node, b.ep, "scroll", direction * notches)] if notches else []

    def _press(self, b: Button) -> list[Gesture]:
        if b.event == INITIAL_PRESS:
            self._long = False
        elif b.event == LONG_PRESS:
            self._long = True
            return [Gesture(b.node, b.ep, "long")]
        elif b.event == LONG_RELEASE:
            return [Gesture(b.node, b.ep, "release")]
        elif b.event == MULTI_PRESS_COMPLETE and b.count is not None:
            long, self._long = self._long, False
            if not long and (kind := PRESS_KINDS.get(b.count)):
                return [Gesture(b.node, b.ep, kind)]
        return []
