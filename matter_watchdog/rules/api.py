"""`Rules`: what a rule file's `setup(w)` receives - the public API (decorators, devices, building blocks,
helpers). The routing behind it lives in `engine.py`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Hashable, Iterable, Iterator, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..protocol import SwitchEvent
from .arbiter import Arbiter
from .devices import LightHandle, PlugHandle, RuleError, SensorHandle, ThermostatHandle
from .gestures import GestureDecoder
from .guard import Guard
from .model import (
    TRANSIENT,
    F,
    Sub,
    Timer,
    parse_time,
    retry,
)
from .settings import device_settings

if TYPE_CHECKING:
    from .engine import RuleEngine

log = logging.getLogger(__name__)


class Rules:
    """The API a rule file gets in `setup(w)`.

    Devices:     sensor(id) thermostat(id) light(id) plug(id)      any_open(*sensors)   inventory(kind)
    Building blocks: arbiter(device) guard(name, sensors, ...)     (see arbiter.py, guard.py, schedule.py)
    Events:      on_sensor on_open on_close on_gesture on_button on_attribute on_change
                 on_availability on_connection
    Time:        every(seconds) daily_at("HH:MM", ...) on_startup on_shutdown
    Helpers:     task(key, coro) cancel(key) is_running(key) state notify(text, key=, cooldown=) buzz(payload) retry(...)
                 record(event, **data) report(provider)
    Context:     name names log settings now() between() sleep() wait() TRANSIENT
    """

    def __init__(self, engine: RuleEngine, name: str) -> None:
        self._e = engine
        self.name = name
        self.log = logging.getLogger(f"matter_watchdog.rules.{name}")
        self.state = engine.state_for(name)
        self.settings: Mapping[str, Any] = engine.settings
        self.retry = retry
        self.TRANSIENT = TRANSIENT

    async def sleep(self, seconds: float) -> None:
        """`asyncio.sleep` (the engine's clock, so tests can run rules fast)."""
        await self._e._sleep(seconds)

    async def wait(self, event: asyncio.Event, seconds: float) -> bool:
        """Wait for `event` for at most `seconds`; True if it was set (e.g. an outage ended)."""
        sleeper = asyncio.ensure_future(self._e._sleep(seconds))
        waiter = asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            waiter.cancel()
        return event.is_set()

    @property
    def connected(self) -> bool | None:
        """Is the link to matterjs-server up right now? (None: no connection has been tried yet.)"""
        return self._e.connected

    def between(self, start: str, end: str) -> bool:
        """True if the local time is within the daily window [start, end) - it may cross midnight
        (`w.between("22:00", "07:00")`)."""
        a, b, clock = parse_time(start), parse_time(end), self._e.now().time()
        return a <= clock < b if a < b else clock >= a or clock < b

    @property
    def names(self) -> Mapping[int, str]:
        """Node id -> name of every device in the JSON inventory."""
        return self._e.config.names

    def now(self) -> datetime:
        """Local time of the machine running the daemon (what daily_at uses)."""
        return self._e.now()

    # -- devices ---------------------------------------------------------------------

    def sensor(self, node_id: int, name: str | None = None) -> SensorHandle:
        return self._e.sensor(node_id, name)

    def thermostat(self, node_id: int) -> ThermostatHandle:
        return self._e.thermostat(node_id)

    def light(self, node_id: int) -> LightHandle:
        return self._e.light(node_id)

    def plug(self, node_id: int) -> PlugHandle:
        return self._e.plug(node_id)

    def inventory(self, kind: str) -> tuple[int, ...]:
        """Node ids of all configured devices of a kind: `"sensor" "thermostat" "light" "plug" "remote"`."""
        return self._e.inventory(kind)

    def device_settings(
        self, rule: str, options: Iterable[str], *, kind: str, listed_only: bool = False, section: Mapping[str, Any] | None = None
    ) -> Iterator[tuple[int, dict[str, Any]]]:
        """`for node_id, cfg in w.device_settings("heating", OPTIONS, kind="thermostat")`: the devices of a kind
        with their options from `rules.settings.<rule>` (default + per-device, validated; see settings.py)."""
        return device_settings(self, rule, options, kind=kind, listed_only=listed_only, section=section)

    def arbiter(self, device: ThermostatHandle | LightHandle | PlugHandle) -> Arbiter:
        """The device's value owner (base value + prioritised overrides), shared by all rule files.
        Write through it instead of calling `set_setpoint` / `turn_on` when several rules care about the device."""
        return self._e.arbiter(device)

    def guard(
        self,
        name: str,
        sensors: Iterable[int | SensorHandle],
        *,
        delay: float,
        on_start: Callable[[], Any],
        on_stop: Callable[[], Any],
        settle: float = 3.0,
    ) -> Guard:
        """"While any of these sensors is open (for `delay` s)": `on_start` once, `on_stop` when all are closed."""
        return Guard(self, name, sensors, delay=delay, on_start=on_start, on_stop=on_stop, settle=settle)

    def any_open(self, *sensors: int | SensorHandle) -> bool:
        """True if any of these sensors is known to be open (unknown counts as closed)."""
        return any(self._e._open.get(_node_id(s)) is True for s in sensors)

    # -- event decorators ---------------------------------------------------------------

    def _register(self, kind: str, decorator: str, match: Callable[[Any], bool]) -> Callable[[F], F]:
        def wrap(fn: F) -> F:
            self._e.subscribe(kind, Sub(self.name, decorator, fn, match))
            return fn

        return wrap

    def on_sensor(self, *sensors: int | SensorHandle) -> Callable[[F], F]:
        """Every report of a contact sensor: `handler(event: SensorEvent)` (`.is_closed`, `.snapshot`).
        No ids = all sensors."""
        return self._register("sensor", "on_sensor", _nodes(sensors))

    def on_open(self, *sensors: int | SensorHandle) -> Callable[[F], F]:
        """A sensor went open (or is reported open for the first time, e.g. at start): `handler(event)`."""
        return self._register("open", "on_open", _nodes(sensors))

    def on_close(self, *sensors: int | SensorHandle) -> Callable[[F], F]:
        """A sensor went closed (or is reported closed for the first time): `handler(event)`."""
        return self._register("close", "on_close", _nodes(sensors))

    def on_attribute(
        self, node: int | Any, cluster: int | None = None, attribute: int | None = None
    ) -> Callable[[F], F]:
        """A raw attribute report of the light / thermostat / plug clusters: `handler(update: AttributeUpdate)`."""
        node_id = _node_id(node)
        return self._register(
            "attribute",
            "on_attribute",
            lambda u: u.node_id == node_id
            and (cluster is None or u.cluster == cluster)
            and (attribute is None or u.attribute == attribute),
        )

    def on_change(self, device: Any, *fields: str, source: str | None = None) -> Callable[[F], F]:
        """A tracked value of a thermostat / light / plug changed: `handler(change: Change)`.
        Optionally only for these `fields` (see `Change`), and only for changes made by the daemon's own
        commands (`source="rule"`) or by somebody else (`source="external"`)."""
        if source not in (None, "rule", "external"):
            raise ValueError("on_change(): source is 'rule' or 'external'.")
        node_id = _node_id(device)
        wanted = frozenset(fields)
        return self._register(
            "change",
            "on_change",
            lambda c: c.node_id == node_id and (not wanted or c.field in wanted) and (source is None or c.source == source),
        )

    def on_availability(self, *nodes: int | Any) -> Callable[[F], F]:
        """A device went offline / came back: `handler(event: NodeAvailability)` (`.available`). No ids = all."""
        return self._register("availability", "on_availability", _nodes(nodes))

    def on_connection(self, fn: F) -> F:
        """The link to matterjs-server went down / up: `handler(connected: bool)`.
        State arrives right *after* `True`, so read devices from a later event or a short delay."""
        self._e.subscribe("connection", Sub(self.name, "on_connection", fn, lambda _: True))
        return fn

    def on_button(self, remote: int | Any, endpoint: int | None = None) -> Callable[[F], F]:
        """Raw Switch-cluster events of a remote: `handler(event: SwitchEvent)`. Replays are dropped."""
        node_id = _node_id(remote)
        return self._register(
            "switch", "on_button", lambda e: e.node_id == node_id and (endpoint is None or e.endpoint == endpoint)
        )

    def on_gesture(
        self,
        remote: int | Any,
        *,
        channel: int | None = None,
        button: int | None = None,
        press: int | None = None,
        up: int | None = None,
        down: int | None = None,
    ) -> Callable[[F], F]:
        """Decoded remote gestures: `handler(gesture: Gesture)` with `gesture.kind` in
        single / double / triple / long / release / scroll (`gesture.notches` > 0 up, < 0 down).

        BILRESA scroll wheel:  `channel=1` (endpoints 3c-2 up, 3c-1 down, 3c press)
        plain press button:    `button=1`   (the button's endpoint)
        anything else:         `press=`, `up=`, `down=` endpoint numbers (also to override a channel; swap
                               `up` and `down` if scrolling goes the wrong way - see `remote monitor`)
        """
        if channel is not None:
            up, down, press = (up or 3 * channel - 2), (down or 3 * channel - 1), (press or 3 * channel)
        elif button is not None:
            press = press or button
        decoder = GestureDecoder(press=press, up=up, down=down)  # raises ValueError if nothing is given
        node_id = _node_id(remote)

        def wrap(fn: F) -> F:
            inner = Sub(self.name, "on_gesture:inner", fn, lambda _: True)

            def deliver(event: SwitchEvent) -> None:
                for gesture in decoder.feed(event):
                    self._e.invoke(inner, (gesture,))

            deliver.__name__ = getattr(fn, "__name__", "gesture")
            self._e.subscribe(
                "switch",
                Sub(self.name, "on_gesture", deliver, lambda e: e.node_id == node_id and e.endpoint in decoder.endpoints),
            )
            return fn

        return wrap

    # -- time ---------------------------------------------------------------------------

    def every(self, seconds: float) -> Callable[[F], F]:
        """Call the handler every `seconds` (first call after the first interval). One run at a time."""
        if seconds <= 0:
            raise ValueError("every(): seconds must be greater than 0")

        def wrap(fn: F) -> F:
            self._e.add_timer(Timer(Sub(self.name, "every", fn, lambda _: True), seconds=seconds))
            return fn

        return wrap

    def daily_at(self, *times: str, weekdays: Iterable[int] | None = None) -> Callable[[F], F]:
        """Call the handler every day at each `"HH:MM"` (local time; Mon=0 ... Sun=6 for `weekdays`).
        Nothing runs at start; the wall clock is polled, so DST changes cannot make it late. No retry:
        wrap commands in `await w.retry(...)` if they must get through."""
        if not times:
            raise ValueError("daily_at(): give at least one time like '07:30'")
        parsed = tuple(parse_time(t) for t in times)
        days = None if weekdays is None else frozenset(weekdays)
        if days is not None and not days <= set(range(7)):
            raise ValueError("daily_at(): weekdays are 0 (Monday) to 6 (Sunday)")

        def wrap(fn: F) -> F:
            self._e.add_timer(Timer(Sub(self.name, "daily_at", fn, lambda _: True), times=parsed, weekdays=days))
            return fn

        return wrap

    def on_startup(self, fn: F) -> F:
        """Once when the daemon starts - *before* the connection exists: for setup, not for device commands."""
        self._e._startup.append(Sub(self.name, "on_startup", fn, lambda _: True))
        return fn

    def on_shutdown(self, fn: F) -> F:
        """Once on a clean shutdown (5 s limit; the connection is gone): for saving things only."""
        self._e._shutdown.append(Sub(self.name, "on_shutdown", fn, lambda _: True))
        return fn

    # -- background tasks -----------------------------------------------------------------

    def task(self, key: Hashable, coro: Awaitable[Any]) -> asyncio.Task[None]:
        """Run `coro` in the background under `key` (unique within this rule file); a task already running
        under the same key is cancelled first - the idiom for "do X after a delay unless Y happens"."""
        return self._e.start_task(self.name, key, coro)

    def cancel(self, key: Hashable) -> bool:
        """Cancel the task under `key`; True if there was one."""
        return self._e.cancel_task(self.name, key)

    def is_running(self, key: Hashable) -> bool:
        return self._e.has_task(self.name, key)

    # -- outputs ----------------------------------------------------------------------------

    async def notify(self, message: str, *, key: str | None = None, cooldown: float | None = None) -> bool:
        """Send a message through the configured channels (`alerts`: script, ntfy, telegram).

        The same `key` (default: the text) is not sent again within `cooldown` seconds (default
        `alerts.cooldown_seconds`), and `alerts.max_per_hour` caps a flood. Returns True if it went out,
        False if it was held back; raises NotificationError if every channel failed."""
        if self._e.alerts is None:
            raise RuleError("notify(): no alert channel in the config's 'alerts' (script, ntfy or telegram).")
        return await self._e.alerts.send(message, key=key, cooldown=cooldown)

    def record(self, event: str, **data: Any) -> None:
        """Add a line to the history file (`rules history`): `w.record("boost", device="Living room")`."""
        self._e.history.record("rule", rule=self.name, event=event, **data)

    def report(self, provider: Callable[[], Mapping[str, Any]]) -> None:
        """Show something in `rules status`: `provider()` returns a JSON-able dict, listed under this rule file."""
        self._e.add_status(self.name, provider)

    async def buzz(self, payload: str) -> None:
        """Send an ASCII payload to the TCP buzzer (needs `buzzer` in the JSON config)."""
        if self._e.buzzer is None:
            raise RuleError("buzz(): no 'buzzer' in the config.")
        payload.encode("ascii")
        await self._e.buzzer.send(payload)


def _node_id(value: Any) -> int:
    node_id = getattr(value, "node_id", value)
    if isinstance(node_id, bool) or not isinstance(node_id, int):
        raise RuleError(f"expected a node id or a device handle, got {value!r}")
    return node_id


def _nodes(values: Iterable[Any]) -> Callable[[Any], bool]:
    ids = frozenset(_node_id(v) for v in values)
    return (lambda event: event.node_id in ids) if ids else (lambda event: True)
