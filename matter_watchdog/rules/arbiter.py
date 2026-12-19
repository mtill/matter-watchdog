"""One owner per device value: a *base* value plus a stack of temporary *overrides*.

Several rules want to decide the same thing (a schedule wants 5.5 degC at 20:00, an open window wants
the minimum, a party mode wants 21). Writing to the device from each of them makes them fight, and the
old answer - "remember the previous value in `w.state` and put it back" - breaks as soon as two rules do
it or the schedule changes meanwhile. The arbiter replaces that:

    heater = w.arbiter(w.thermostat(21))

    heater.set_base(18)                                   # what it should be when nothing overrides it
    heater.override("window", heater.minimum, priority=50, enforce=True)    # strongest override wins
    heater.release("window")                              # back to the base - *the newest one*, even if
                                                          # a schedule changed it while the window was open

* `set_base(v)` is the normal desired value (a schedule, a default). While an override is active it is only
  remembered, never written.
* `override(source, v, priority=, enforce=)` takes the device over. The highest priority wins (the newest
  one on a tie); `enforce=True` keeps writing it every `interval` seconds (a value changed by hand
  meanwhile is put back), otherwise it is written once.
* `release(source)` ends one override; when the last one ends, the base is written once.
* `override(..., duration=7200)` ends by itself after that many seconds (a "boost"); the deadline is saved,
  so a restart in between still ends it on time.
* `override(..., snapshot=False)` leaves the base alone instead of remembering what the device had: the
  right thing for a manual change that should only last a while - afterwards the *schedule's* value
  returns, not the manual one.
* The first override remembers what the device had (`read()`) as the base, and that is saved in
  `w.state` while any override is active - a restart in the middle of it still restores it.

A value is only written when the device does not already have it, and transient failures (device
unreachable) are retried; a rejected value (out of range) is logged and not retried.
"""

from __future__ import annotations

import itertools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import Rules

# What the base value is waiting for: nothing, to be written (no override is active), or for the overrides to end.
_IDLE, _PENDING, _HELD = "idle", "pending", "held"


@dataclass(frozen=True, slots=True)
class _Claim:
    value: Any  # a value, or a callable evaluated whenever it is written (e.g. `lambda: heater.minimum`)
    priority: int
    enforce: bool
    order: int
    until: datetime | None = None

    def resolve(self) -> Any:
        return self.value() if callable(self.value) else self.value


class Arbiter:
    def __init__(
        self,
        w: Rules,
        name: str,
        *,
        read: Callable[[], Any],
        write: Callable[[Any], Awaitable[Any]],
        same: Callable[[Any, Any], bool] | None = None,
        interval: float = 30.0,
        retry_interval: float = 30.0,
    ) -> None:
        self._w, self.name = w, name
        self._read, self._write_value = read, write
        self._same = same or (lambda a, b: a == b)
        self._interval, self._retry = interval, retry_interval
        self._overrides: dict[str, _Claim] = {}
        self._order = itertools.count()
        self._key = f"restore:{name}"  # in the rule file's `w.state`: the base to put back, while overridden
        self._base: Any = w.state.get(self._key)
        # after a restart in the middle of an override the base is still waiting for that override's release
        self._mode = _HELD if self._key in w.state else _IDLE
        self._on_done: Callable[[], None] | None = None  # of a base that is waiting to be written
        self._task_key = ("arbiter", name)
        self._resumed = False
        w.on_startup(self._resume)  # a restart in the middle of a timed override: end it on time

    # -- the API ------------------------------------------------------------------------------------

    @property
    def overridden(self) -> bool:
        """True while an override is active (or a restore after a restart is still waiting)."""
        return bool(self._overrides) or self._mode == _HELD

    @property
    def base(self) -> Any:
        return self._base

    def has(self, source: str) -> bool:
        """True if the override `source` is active."""
        return source in self._overrides

    def status(self) -> dict[str, Any]:
        """For `rules status`: the base and every active override."""
        return {
            "base": self._base,
            "overridden": self.overridden,
            "restore_pending": self._mode == _HELD,
            "overrides": [
                {
                    "source": source,
                    "value": _describe(claim),
                    "priority": claim.priority,
                    "enforce": claim.enforce,
                    "until": claim.until.isoformat(timespec="seconds") if claim.until else None,
                }
                for source, claim in sorted(self._overrides.items(), key=lambda kv: -kv[1].priority)
            ],
        }

    def set_base(self, value: Any, *, on_done: Callable[[], None] | None = None) -> None:
        """The value the device should have when nothing overrides it. `on_done` runs once it is written
        (or, during an override, once it is remembered for the restore)."""
        self._base = value
        self._record("base", value=value, held=self.overridden)
        if self.overridden:
            self._hold()
            if on_done:
                on_done()
            return
        self._mode, self._on_done = _PENDING, on_done
        self._kick()

    def override(
        self,
        source: str,
        value: Any,
        *,
        priority: int = 10,
        enforce: bool = False,
        duration: float | None = None,
        snapshot: bool = True,
    ) -> None:
        """Take the device over under the name `source` (setting it again replaces that source's claim).

        `duration` (seconds) ends the override by itself; calling again restarts the countdown.
        `snapshot=False`: the base stays what `set_base` last said instead of what the device has now."""
        until = None if duration is None else self._w.now() + timedelta(seconds=duration)
        claim = _Claim(value, priority, enforce, next(self._order), until)
        old = self._overrides.get(source)
        unchanged = old is not None and (old.value, old.priority, old.enforce) == (value, priority, enforce)
        if old is not None and unchanged and until is None and old.until is None:
            return  # nothing new: do not restart a running task
        if not self.overridden:
            self._take_over(snapshot)
        self._overrides[source] = claim
        self._arm_expiry(source, claim)
        self._record("override", source=source, value=_describe(claim), priority=priority, until=until)
        if not unchanged:
            self._kick()

    def _hold(self) -> None:
        """The base waits for the overrides to end (saved, so that a restart in between still restores it)."""
        self._mode = _HELD
        self._w.state[self._key] = self._base

    def _take_over(self, snapshot: bool) -> None:
        """The first override starts: decide what the base is that comes back afterwards."""
        if self._mode == _PENDING:  # the base was never written: it is the newer intent, it waits for the override
            done, self._on_done = self._on_done, None
            self._hold()
            if done:
                done()
        elif snapshot or self._base is None:
            if (current := self._read()) is not None:  # what the device has now
                self._base = current
                self._hold()
        else:  # snapshot=False: the base stays what set_base said
            self._hold()

    def release(self, source: str) -> None:
        """End one override (unknown sources are fine). When none is left, the base is written back."""
        self._w.cancel(self._expiry_key(source))
        self._end(source, "release")

    def remaining(self, source: str) -> float | None:
        """Seconds left of a timed override (None: not active or not timed)."""
        claim = self._overrides.get(source)
        if claim is None or claim.until is None:
            return None
        return max(0.0, (claim.until - self._w.now()).total_seconds())

    def _end(self, source: str, event: str) -> None:
        """Drop an override (by release or because its time is up) and let the next one - or the base - take over."""
        had = self._overrides.pop(source, None) is not None
        self._w.state.pop(self._expiry_state(source), None)
        if had:
            self._record(event, source=source)
        if self._overrides or self._mode != _IDLE:
            self._kick()
        else:
            self._w.cancel(self._task_key)

    # -- timed overrides -------------------------------------------------------------------------------

    def _expiry_key(self, source: str) -> tuple[str, str, str]:
        return ("arbiter-expiry", self.name, source)

    def _expiry_state(self, source: str) -> str:
        return f"expire:{self.name}:{source}"

    def _arm_expiry(self, source: str, claim: _Claim) -> None:
        self._w.cancel(self._expiry_key(source))
        if claim.until is None:
            self._w.state.pop(self._expiry_state(source), None)
            return
        self._w.state[self._expiry_state(source)] = claim.until.isoformat()
        delay = max(0.0, (claim.until - self._w.now()).total_seconds())
        self._w.task(self._expiry_key(source), self._expire(source, delay, claim.order))

    async def _expire(self, source: str, delay: float, order: int | None = None) -> None:
        """End `source` after `delay`. With an `order`, only that very claim (a newer one replaced it: stale);
        without, whatever is there (resuming after a restart, when the claim itself is gone)."""
        await self._w.sleep(delay)
        claim = self._overrides.get(source)
        if order is not None and (claim is None or claim.order != order):
            return
        self._end(source, "expire")

    def _resume(self) -> None:
        """At start: deadlines saved by a previous run. Their overrides are gone with the old process, but the
        device may still hold the overridden value (`restore` is pending) - end them when they are due."""
        if self._resumed:
            return
        self._resumed = True
        prefix = f"expire:{self.name}:"
        for key in self._w.state.keys():
            if not key.startswith(prefix):
                continue
            source = key[len(prefix):]
            try:
                until = datetime.fromisoformat(self._w.state[key])
            except (TypeError, ValueError):
                self._w.state.pop(key, None)
                continue
            if self._mode != _HELD:
                self._w.state.pop(key, None)  # nothing to restore: the deadline means nothing
                continue
            delay = max(0.0, (until - self._w.now()).total_seconds())
            self._w.task(self._expiry_key(source), self._expire(source, delay))

    def _record(self, event: str, **data: Any) -> None:
        self._w._e.history.record("arbiter", device=self.name, event=event, **data)

    # -- the worker -------------------------------------------------------------------------------------

    def _winner(self) -> tuple[str, _Claim] | None:
        return max(self._overrides.items(), key=lambda kv: (kv[1].priority, kv[1].order), default=None)

    def _kick(self) -> None:
        self._w.task(self._task_key, self._run())

    async def _run(self) -> None:
        while True:
            if (top := self._winner()) is not None:
                source, claim = top
                await self._ensure(claim.resolve(), source)
                if not claim.enforce:
                    return
                await self._w.sleep(self._interval)
                continue
            if self._mode == _IDLE:
                return
            await self._ensure(self._base, "base")  # no override left: the base, once
            done, self._on_done, self._mode = self._on_done, None, _IDLE
            self._w.state.pop(self._key, None)
            if done:
                done()
            return

    async def _ensure(self, target: Any, by: str) -> None:
        """Write `target` unless the device has it; retry while it is unreachable."""
        if target is None:
            return
        while True:
            if (current := self._read()) is not None and self._same(current, target):
                return
            try:
                await self._write_value(target)
                self._record("write", value=target, by=by)
                return
            except self._w.TRANSIENT as e:
                self._w.log.error("%s: could not set %r (retrying in %gs): %s", self.name, target, self._retry, e)
                await self._w.sleep(self._retry)

    def __repr__(self) -> str:
        top = self._winner()
        return f"<Arbiter {self.name} base={self._base!r} override={top[1].value if top else None!r}>"


def setpoint_same(a: float, b: float) -> bool:
    return abs(a - b) < 0.05  # the device reports 0.01 degC steps; setpoints are rounded to 0.5


def light_same(current: Any, target: Any) -> bool:
    """Light values are `True`/`False` (on/off) or a dict of `on`, `brightness`, `kelvin`, `rgb`.
    A colour (`rgb`) cannot be read back, so a target with one is always written."""
    if isinstance(target, bool):
        return bool(current["on"] is target)
    if "rgb" in target:
        return False
    if target.get("on") is False:
        return bool(current["on"] is False)
    if current["on"] is not True:
        return False
    brightness, kelvin = target.get("brightness"), target.get("kelvin")
    if brightness is not None and (current["brightness"] is None or abs(current["brightness"] - brightness) > 2):
        return False
    return not (kelvin is not None and (current["kelvin"] is None or abs(current["kelvin"] - kelvin) > 60))


async def light_write(light: Any, target: Any) -> None:
    if isinstance(target, bool):
        await (light.turn_on() if target else light.turn_off())
    elif target.get("on") is False:
        await light.turn_off()
    else:
        await light.apply(brightness=target.get("brightness"), kelvin=target.get("kelvin"), rgb=target.get("rgb"))


def _describe(claim: _Claim) -> Any:
    try:
        return claim.resolve()
    except Exception:  # noqa: BLE001 - a callable that cannot be evaluated right now (device unknown)
        return "?"


def arbiter_for(owner: Rules, device: Any) -> Arbiter:
    """The arbiter of a thermostat (setpoint), light (on/off or a dict of values) or plug (on/off)."""
    from .devices import LightHandle, PlugHandle, RuleError, ThermostatHandle

    name = f"{device.kind}-{device.node_id}"
    if isinstance(device, ThermostatHandle):
        return Arbiter(owner, name, read=lambda: device.setpoint, write=device.set_setpoint, same=setpoint_same)
    if isinstance(device, LightHandle):
        return Arbiter(
            owner,
            name,
            read=lambda: None
            if device.is_on is None
            else {"on": device.is_on, "brightness": device.brightness, "kelvin": device.kelvin},
            write=lambda target: light_write(device, target),
            same=light_same,
        )
    if isinstance(device, PlugHandle):
        return Arbiter(owner, name, read=lambda: device.is_on, write=lambda on: device.turn_on() if on else device.turn_off())
    raise RuleError(f"arbiter(): expected a thermostat, light or plug handle, got {device!r}.")
