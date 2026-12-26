"""One owner per device value: a *base* value plus a stack of temporary *overrides*.

Several rules want to decide the same thing (a schedule wants 5.5 degC at 20:00, an open window wants the
minimum, a party mode wants 21). Writing from each of them makes them fight, and "remember the old value and put
it back" breaks as soon as two rules do it or the schedule changes meanwhile. The arbiter replaces that:

    heater = w.arbiter(w.thermostat(21))
    heater.set_base(18)                                   # what it should be when nothing overrides it
    heater.override("window", heater.minimum, priority=50, enforce=True)    # the strongest override wins
    heater.release("window")                              # back to the base - the *current* one

* `set_base(v)`      the normal value (a schedule, a default). While an override is active it is only remembered.
* `override(source, v, priority=, enforce=, duration=, snapshot=)`  take the device over. `enforce` keeps it that
  way: a hand-made change is put back `SETTLE` seconds after it is reported, and the value is re-checked every
  `SAFETY` seconds in case a report got lost; `duration` ends it by itself (even across a restart);
  `snapshot=False` keeps the base at what `set_base` last said instead of what the device has right now.
  `v` may be a callable, evaluated whenever it is written (`lambda: heater.minimum`).
* `release(source)`  end one override; when the last one ends, the base is written once.

The first override remembers what the device had as the base. The base is saved while it is owed to the device,
so a restart in between still restores it. Values are written only if the device does not already have them
(a re-check reads the tracked state, it sends nothing); an unreachable device is retried. Enforcing is driven by the
device's own reports, not by a timer, so a battery device is not woken up for nothing: our own write coming back
does not trigger another one, and a late confirmation is not mistaken for a failure. What a value is (a setpoint, on/off, a dict for lights) is the device's
`get() / put() / same()`.
"""

import itertools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from .errors import TRANSIENT

if TYPE_CHECKING:
    from .devices import Device
    from .hub import Hub

log = logging.getLogger("matter_watchdog")


@dataclass(frozen=True, slots=True)
class Claim:
    value: Any
    priority: int
    enforce: bool
    order: int
    until: datetime | None = None

    def resolve(self) -> Any:
        return self.value() if callable(self.value) else self.value


class Arbiter:
    SETTLE = 5.0  # seconds after a hand-made change before it is put back (a dial turned click by click is one change)
    SAFETY = 600.0  # seconds between re-checks of an enforced override (a missed report, a silent drift)
    RETRY = 30.0  # seconds between attempts while the device is unreachable

    def __init__(self, hub: "Hub", device: "Device") -> None:
        self.hub, self.device, self.name = hub, device, f"{device.kind}-{device.node}"
        self.claims: dict[str, Claim] = {}
        self._order = itertools.count()
        self._store = hub.state.section("arbiters")
        saved = self._store.get(self.name) or {}
        self.base: Any = saved.get("base")
        self.owed = self.name in self._store  # the base still has to reach the device (pending, or waiting for overrides)
        self._until: dict[str, str] = {}
        self._done: Callable[[], None] | None = None
        from .hub import Sub  # here, not at the top: hub.py imports this module

        hub.bus.subs.append(Sub("change", self._on_change, self, self.name))  # owned by the arbiter: outlives a rule reload
        for source, iso in (saved.get("until") or {}).items():  # a restart in the middle of a timed override: end it on time
            try:
                until = datetime.fromisoformat(iso)
            except (TypeError, ValueError):
                continue
            if self.owed:
                self._until[source] = iso
                self._timer(source, until)

    # -- the API ---------------------------------------------------------------------------------

    @property
    def overridden(self) -> bool:
        return bool(self.claims)

    @property
    def enforced(self) -> bool:
        """Is a hand-made change put back right now?"""
        top = self._top()
        return top is not None and top.enforce

    def has(self, source: str) -> bool:
        return source in self.claims

    def remaining(self, source: str) -> float | None:
        """Seconds left of a timed override (None: not active or not timed)."""
        claim = self.claims.get(source)
        return None if claim is None or claim.until is None else max(0.0, (claim.until - self.hub.now()).total_seconds())

    def set_base(self, value: Any, on_done: Callable[[], None] | None = None) -> None:
        """The value the device should have when nothing overrides it. `on_done` runs once it is written (or, during
        an override, once it is remembered for the restore)."""
        self.base, self.owed, self._done = value, True, on_done
        self._record("base", value=value, held=self.overridden)
        self._save()
        if self.overridden:
            self._finish()
        else:
            self._kick()

    def override(self, source: str, value: Any, *, priority: int = 10, enforce: bool = False,
                 duration: float | None = None, snapshot: bool = True) -> None:
        """Take the device over under the name `source` (again: replaces that source's claim)."""
        until = None if duration is None else self.hub.now() + timedelta(seconds=duration)
        old = self.claims.get(source)
        unchanged = old is not None and (old.value, old.priority, old.enforce) == (value, priority, enforce)
        if unchanged and until is None and old.until is None:  # type: ignore[union-attr]
            return
        if not self.claims:
            self._take_over(snapshot)
        self.claims[source] = Claim(value, priority, enforce, next(self._order), until)
        if until is None:
            self._until.pop(source, None)
            self.hub.tasks.cancel(("expire", self.name, source))
        else:
            self._until[source] = until.isoformat()
            self._timer(source, until, self.claims[source].order)
        self._save()
        self._record("override", source=source, value=self._describe(self.claims[source]), priority=priority, until=until)
        if not unchanged:
            self._kick()

    def release(self, source: str) -> None:
        """End one override (an unknown source is fine). When none is left, the base is written back."""
        self.hub.tasks.cancel(("expire", self.name, source))
        self._end(source, "release")

    def status(self) -> dict[str, Any]:
        top = sorted(self.claims.items(), key=lambda kv: -kv[1].priority)
        return {"base": self.base, "owed": self.owed, "overrides": [
            {"source": s, "value": self._describe(c), "priority": c.priority, "enforce": c.enforce,
             "until": c.until.isoformat(timespec="seconds") if c.until else None} for s, c in top]}

    # -- internals -------------------------------------------------------------------------------

    def _take_over(self, snapshot: bool) -> None:
        """The first override starts: decide what the base is that comes back afterwards."""
        if self.owed:  # a base that is still pending (or remembered across a restart) is the newer intent
            self._finish()
            return
        if snapshot or self.base is None:
            if (current := self.device.get()) is None:
                return  # the device is unknown: nothing to restore
            self.base = current
        self.owed = True
        self._save()

    def _end(self, source: str, event: str) -> None:
        had = self.claims.pop(source, None) is not None
        self._until.pop(source, None)
        self._save()
        if had:
            self._record(event, source=source)
        if self.claims or self.owed:
            self._kick()
        else:
            self.hub.tasks.cancel(("arbiter", self.name))

    def _timer(self, source: str, until: datetime, order: int | None = None) -> None:
        async def expire() -> None:
            await self.hub.sleep(max(0.0, (until - self.hub.now()).total_seconds()))
            claim = self.claims.get(source)
            if order is None or (claim is not None and claim.order == order):  # not replaced by a newer claim meanwhile
                self._end(source, "expire")

        self.hub.tasks.start(expire(), key=("expire", self.name, source), label=self.name)

    def _kick(self, delay: float = 0.0) -> None:
        self.hub.tasks.start(self._run(delay), key=("arbiter", self.name), label=self.name)

    def _top(self) -> Claim | None:
        return max(self.claims.values(), key=lambda c: (c.priority, c.order), default=None)

    def _on_change(self, change: Any) -> None:
        """The controlled value changed behind our back (or was re-synced after a reconnect): put it back, once it has settled.
        Our own write coming back (`source == "rule"`) is ignored - that is what keeps this from looping."""
        try:
            top = self._top()
            if (top is not None and top.enforce and change.device is self.device and change.source != "rule"
                    and change.field in self.device.CONTROLS):
                self._kick(self.SETTLE)  # restarts the run: a burst of changes becomes one write
        except Exception:  # a bus handler never raises
            log.exception("%s: could not react to %r", self.name, change)

    async def _run(self, delay: float = 0.0) -> None:
        if delay:
            await self.hub.sleep(delay)
        while True:
            if (claim := self._top()) is not None:
                await self._ensure(claim.resolve())
                if not claim.enforce:
                    return
                await self.hub.sleep(self.SAFETY)
                continue
            if self.owed:
                await self._ensure(self.base)  # no override left: the base, once
                self.owed = False
                self._save()
                self._finish()
            return

    async def _ensure(self, target: Any) -> None:
        """Write `target` unless the device has it; retry while it is unreachable."""
        while target is not None:
            if (current := self.device.get()) is not None and self.device.same(current, target):
                return
            try:
                await self.device.put(target)
                self._record("write", value=target)
                return
            except TRANSIENT as e:
                log.error("%s: could not set %r (retrying in %gs): %s", self.device.name, target, self.RETRY, e)
                await self.hub.sleep(self.RETRY)

    def _finish(self) -> None:
        done, self._done = self._done, None
        if done:
            done()

    def _save(self) -> None:
        if self.owed or self._until:
            self._store[self.name] = {"base": self.base, "until": dict(self._until)}
        else:
            self._store.pop(self.name, None)

    def _record(self, event: str, **data: Any) -> None:
        self.hub.history.record("arbiter", device=self.device.name, node=self.device.node, event=event, **data)

    @staticmethod
    def _describe(claim: Claim) -> Any:
        try:
            return claim.resolve()
        except Exception:  # noqa: BLE001 - a callable that cannot be evaluated right now
            return "?"
