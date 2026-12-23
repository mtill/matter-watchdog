"""Rules: Python files that decide what happens. Every `*.py` in the rules directory (not starting with `_`)
defines `setup(w)` and registers handlers on `w`, a `Rules` object that belongs to that file.

`setup` only *registers*; nothing runs until the rule set is activated. That is what makes a reload safe: the new
rules are loaded completely first, and only if that works do they replace the running ones. A handler is a plain
function or a coroutine (coroutines run as tasks, so a slow handler never blocks anything); a failing handler is
logged and nothing else is affected.
"""

import asyncio
import difflib
import importlib.util
import inspect
import logging
import sys
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, time, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

from .arbiter import Arbiter
from .config import Config, check_keys
from .devices import Change, Device, Light, Plug, Remote, Sensor, Thermostat
from .errors import TRANSIENT, NotifyError, SetupError
from .gestures import GestureDecoder
from .guard import Guard
from .hub import Hub, Sub
from .persist import Section
from .schedule import parse_time, parse_weekdays
from .settings import Validator, flag, merge, validate
from .tasks import Tasks, isolate, log_failure

F = TypeVar("F", bound=Callable[..., Any])
_ANY: Any = object()
DAILY_POLL = 30.0  # seconds between looks at the wall clock for `daily_at` (DST-proof)


def due(times: Iterable[time], weekdays: frozenset[int] | None, last: datetime, now: datetime) -> bool:
    """Did one of the daily `times` pass in (last, now]?"""
    day = last.date()
    while day <= now.date():
        if weekdays is None or day.weekday() in weekdays:
            if any(last < datetime.combine(day, t) <= now for t in times):
                return True
        day += timedelta(days=1)
    return False


class Rules:
    """What `w` is in `setup(w)`. Devices, events, timers, helpers."""

    def __init__(self, hub: Hub, name: str, settings: Mapping[str, Any]) -> None:
        self.hub, self.name = hub, name
        self.log = logging.getLogger(f"matter_watchdog.{name}")
        self.settings: Mapping[str, Any] = MappingProxyType(dict(settings))
        self.names = hub.cfg.names
        self.state: Section = hub.state.section(f"rules:{name}")  # persistent: JSON values, survives restarts
        self.tasks = Tasks()
        self._locks: dict[Any, asyncio.Lock] = {}
        self._subs: list[Sub] = []
        self._timers: list[tuple[str, Callable[[], Any]]] = []
        self._startup: list[tuple[str, Callable[[], Any]]] = []
        self._shutdown: list[tuple[str, Callable[[], Any]]] = []
        self._reports: list[Callable[[], Mapping[str, Any]]] = []
        self.labels: list[str] = []  # what was registered (for `check`)

    # -- devices -----------------------------------------------------------------------------------

    # A device is given by its config id ("esstisch_light") or its node id.

    def _node(self, ref: int | str, kind: str) -> int:
        return self.node(ref, kind) if isinstance(ref, str) else ref

    def sensor(self, node: int | str, name: str | None = None) -> Sensor:
        """Any contact sensor; it need not be in the config."""
        return self.hub.device("sensor", self._node(node, "sensor"), name)  # type: ignore[return-value]

    def thermostat(self, node: int | str) -> Thermostat:
        return self.hub.device("thermostat", self._node(node, "thermostat"))  # type: ignore[return-value]

    def light(self, node: int | str) -> Light:
        return self.hub.device("light", self._node(node, "light"))  # type: ignore[return-value]

    def plug(self, node: int | str) -> Plug:
        return self.hub.device("plug", self._node(node, "plug"))  # type: ignore[return-value]

    def remote(self, node: int | str) -> Remote:
        return self.hub.device("remote", self._node(node, "remote"))  # type: ignore[return-value]

    def devices(self, kind: str) -> list[Any]:
        """Every configured device of this kind, as device objects (`for heater in w.devices("thermostat")`)."""
        return [self.hub.device(kind, n) for n in self.inventory(kind)]

    def section(self, rule: str, schema: Mapping[str, Validator], required: Iterable[str] = ()) -> dict[str, Any] | None:
        """Validated `rule_settings.<rule>` for a rule that is not per device; None (and a warning) if it is missing."""
        if (raw := self.settings.get(rule)) is None:
            self.log.warning("No rule_settings.%s in the config: this rule does nothing.", rule)
            return None
        cfg = validate(raw, schema, rule)
        if missing := [k for k in required if cfg.get(k) is None]:
            raise SetupError(f"{rule}.{missing[0]}: required")
        return cfg

    def inventory(self, kind: str) -> list[int]:
        """Node ids of every configured device of this kind."""
        return self.hub.cfg.of_kind(kind)

    def node(self, ident: Any, *kinds: str) -> int:
        """Node id of the configured device with this id (of one of `kinds`, if given)."""
        specs = self.hub.cfg.devices.items()
        known = {s.id: n for n, s in specs if not kinds or s.kind in kinds}
        if not isinstance(ident, str) or ident not in known:
            what = " or ".join(kinds) or "device"
            hint = difflib.get_close_matches(str(ident), list(known), n=1)
            raise SetupError(f"{ident!r} is not the id of a configured {what}" + (f". Did you mean {hint[0]!r}?" if hint else ""))
        return known[ident]

    def node_list(self, *kinds: str) -> Validator:
        """Validator: a non-empty list of device ids, converted to node ids."""
        def check(v: Any) -> list[int]:
            if not isinstance(v, list) or not v:
                raise ValueError(f"a non-empty list of device ids, got {v!r}")
            try:
                return [self.node(ident, *kinds) for ident in v]
            except SetupError as e:
                raise ValueError(str(e)) from None
        return check

    def any_open(self, *sensors: Sensor) -> bool:
        return any(s.is_open for s in sensors)

    def arbiter(self, device: Thermostat | Light | Plug) -> Arbiter:
        """The device's one arbiter, shared by every rule file (see arbiter.py)."""
        return self.hub.arbiter(device)

    def guard(self, name: str, sensors: Iterable[int], *, delay: float, on_start: Callable[[], Any],
              on_stop: Callable[[], Any], settle: float = 3.0) -> Guard:
        return Guard(self, f"{self.name}:{name}", sensors, delay=delay, on_start=on_start, on_stop=on_stop, settle=settle)

    def device_settings(self, rule: str, schema: Mapping[str, Validator], *, kind: str | tuple[str, ...],
                        listed_only: bool = False, section: Mapping[str, Any] | None = None) -> list[tuple[int, dict[str, Any]]]:
        """The devices a rule handles with their options: `for node, cfg in w.device_settings(...)`.

        Reads `rule_settings.<rule>` (see settings.py): every configured device of `kind` (one or several) gets the `default` options
        with its own `per_device.<id>` entry on top; with `listed_only` only devices that have an entry. Devices with
        `"enabled": false` are skipped. A rule without settings logs a warning and handles nothing. `section`: use
        this settings object instead of `rule_settings.<rule>` (for rules with several parts)."""
        section = self.settings.get(rule) if section is None else section
        if section is None:
            self.log.warning("No rule_settings.%s in the config: this rule does nothing.", rule)
            return []
        check_keys(section, ("default", "per_device"), rule)
        kinds = (kind,) if isinstance(kind, str) else kind
        inventory = [n for k in kinds for n in self.inventory(k)]
        listed: dict[int, Any] = {}
        for ident, options in (section.get("per_device") or {}).items():
            try:
                listed[self.node(ident, *kinds)] = options or {}
            except SetupError as e:
                raise SetupError(f"{rule}.per_device: {e}") from None
        out = []
        for node in listed if listed_only else inventory:
            options = validate(merge(section.get("default") or {}, listed.get(node, {})), {**schema, "enabled": flag}, f"{rule}[{self.hub.cfg.devices[node].id}]")
            if options.get("enabled", True):
                out.append((node, options))
        return out

    # -- events ------------------------------------------------------------------------------------

    def _subscribe(self, kind: str, match: Callable[[Any], bool], fn: F, decorator: str,
                   transform: Callable[[Any], Iterable[Any]] = lambda event: (event,)) -> F:
        label = f"{self.name}.{getattr(fn, '__name__', '?')} @{decorator}"
        run = isolate(label, fn, lambda coro, lbl: self.tasks.start(coro, label=lbl))

        def call(event: Any) -> None:
            try:
                if match(event):
                    for argument in transform(event):
                        run(argument)
            except Exception as e:  # noqa: BLE001
                log_failure(label, e)

        self._subs.append(Sub(kind, call, self, label))
        self.labels.append(label)
        return fn

    def on_change(self, *devices: Device, fields: Iterable[str] = (), source: str | None = None,
                  to: Any = _ANY, when: Callable[[Change], bool] | None = None) -> Callable[[F], F]:
        """`handler(change)` when a tracked value changed - or was reported for the first time (`change.old` is None).

        Filters (all optional, all must match): `devices` (none: any), `fields` (thermostat: temperature setpoint mode
        demand; light: on level mireds; plug: on power_w voltage_v current_a energy_kwh; any: battery_percent
        battery_level battery_replace), `source="external"` (not our own writes), `to=` (the new value), `when=` (a
        function of the change: `when=lambda c: c.new > 50`). `change.snapshot`: a state re-sync, not a live report.
        A handler that takes no parameter is called without the change."""
        nodes, wanted = {d.node for d in devices}, tuple(fields)
        return lambda fn: self._subscribe(
            "change", lambda c: (not nodes or c.device.node in nodes) and (not wanted or c.field in wanted)
            and (source is None or c.source == source) and (to is _ANY or (c.new == to and isinstance(c.new, bool) == isinstance(to, bool)))
            and (when is None or when(c)), fn, "on_change")

    def _contact(self, sensors: tuple[Sensor, ...], closed: bool, decorator: str) -> Callable[[F], F]:
        nodes = {s.node for s in sensors}
        return lambda fn: self._subscribe(
            "change", lambda c: c.field == "closed" and c.new is closed and (not nodes or c.device.node in nodes), fn, decorator)

    def on_open(self, *sensors: Sensor) -> Callable[[F], F]:
        """`handler(change)`: a contact sensor opened (no sensors: all of them). `change.snapshot`: a re-sync."""
        return self._contact(sensors, False, "on_open")

    def on_close(self, *sensors: Sensor) -> Callable[[F], F]:
        return self._contact(sensors, True, "on_close")

    def on_gesture(self, remote: Remote | int, *, channel: int | None = None, button: int | None = None,
                   press: int | None = None, up: int | None = None, down: int | None = None) -> Callable[[F], F]:
        """`handler(gesture)`: `.kind` single / double / triple / long / release / scroll (`.notches` > 0 up, < 0 down).

        BILRESA scroll wheel `channel=1` (endpoints 3c-2 up, 3c-1 down, 3c press), plain button `button=1`, or give
        `press=`, `up=`, `down=` endpoints (swap up and down if scrolling goes the wrong way; `matter_watchdog monitor`
        shows the real endpoints)."""
        if channel is not None:
            up, down, press = up or 3 * channel - 2, down or 3 * channel - 1, press or 3 * channel
        elif button is not None:
            press = press or button
        decoder, node = GestureDecoder(press, up, down), getattr(remote, "node", remote)
        return lambda fn: self._subscribe("button", lambda b: b.node == node and b.ep in decoder.endpoints, fn, "on_gesture", decoder.feed)

    def on_attribute(self, node: int, cluster: int | None = None, attribute: int | None = None) -> Callable[[F], F]:
        """`handler(attr)` for raw attribute reports of a node (optionally one cluster / attribute)."""
        return lambda fn: self._subscribe(
            "attr", lambda a: a.node == node and cluster in (None, a.cluster) and attribute in (None, a.attr), fn, "on_attribute")

    def on_availability(self, *nodes: int) -> Callable[[F], F]:
        """`handler(avail)` (`.node`, `.available`) when a device goes offline / comes back (no nodes: all)."""
        return lambda fn: self._subscribe("availability", lambda a: not nodes or a.node in nodes, fn, "on_availability")

    def on_connection(self, fn: F) -> F:
        """`handler(up: bool)` when the websocket goes down / comes up (the state is complete on `True`)."""
        return self._subscribe("connection", lambda up: True, fn, "on_connection")

    def on_startup(self, fn: F) -> F:
        """Once at start, *before* the connection exists (no device commands yet; use `on_connection` or a timer)."""
        self._startup.append((f"{self.name}.{fn.__name__}", fn))
        self.labels.append(f"{self.name}.{fn.__name__} @on_startup")
        return fn

    def on_shutdown(self, fn: F) -> F:
        """Once on a clean shutdown (at most 5 s)."""
        self._shutdown.append((f"{self.name}.{fn.__name__}", fn))
        self.labels.append(f"{self.name}.{fn.__name__} @on_shutdown")
        return fn

    def every(self, seconds: float) -> Callable[[F], F]:
        """Periodically, one run at a time."""
        def register(fn: F) -> F:
            async def loop() -> None:
                while True:
                    await self.sleep(seconds)
                    await self._inline(f"{self.name}.{fn.__name__}", fn)
            self._timers.append((f"every {seconds:g}s", loop))
            self.labels.append(f"{self.name}.{fn.__name__} @every({seconds:g})")
            return fn
        return register

    def daily_at(self, *times: str, weekdays: Iterable[int | str] | None = None) -> Callable[[F], F]:
        """At these local times (`"07:00"`), optionally on some weekdays (0-6 or "mon"). Nothing runs at start and
        there is no retry (use `w.retry`)."""
        at, days = [parse_time(t) for t in times], parse_weekdays(None if weekdays is None else list(weekdays))

        def register(fn: F) -> F:
            async def loop() -> None:
                last = self.now()
                while True:
                    await self.sleep(DAILY_POLL)
                    now = self.now()
                    if due(at, days, last, now):
                        await self._inline(f"{self.name}.{fn.__name__}", fn)
                    last = now
            self._timers.append(("daily", loop))
            self.labels.append(f"{self.name}.{fn.__name__} @daily_at({', '.join(times)})")
            return fn
        return register

    @staticmethod
    async def _inline(label: str, fn: Callable[[], Any]) -> None:
        """A timer's handler runs inside the timer's task; a failure never ends the timer."""
        try:
            if inspect.isawaitable(result := fn()):
                await result
        except Exception as e:  # noqa: BLE001
            log_failure(label, e)

    # -- helpers -----------------------------------------------------------------------------------

    def task(self, key: Any, coro: Any) -> None:
        """A background task under `key`; starting another with the same key replaces it ("do X after a delay unless
        Y happens"). Only inside handlers, not in `setup`."""
        self.tasks.start(coro, key=key, label=self.name)

    def after(self, seconds: float, fn: Callable[[], Any], key: Any = None) -> Any:
        """Call `fn()` (function or coroutine function) once in `seconds`. Calling again with the same key restarts the
        countdown (a debounce); `w.cancel(key)` aborts it. Returns the key (default: one per function)."""
        key = ("after", getattr(fn, "__qualname__", id(fn))) if key is None else key

        async def later() -> None:
            await self.sleep(seconds)
            await self._inline(f"{self.name}.after", fn)

        self.task(key, later())
        return key

    def lock(self, key: Any = None) -> asyncio.Lock:
        """One `asyncio.Lock` per key: handlers run as concurrent tasks, `async with w.lock("remote"):` serialises them."""
        return self._locks.setdefault(key, asyncio.Lock())

    def cancel(self, key: Any) -> bool:
        return self.tasks.cancel(key)

    def is_running(self, key: Any) -> bool:
        return self.tasks.running(key)

    async def sleep(self, seconds: float) -> None:
        await self.hub.sleep(seconds)

    async def wait(self, event: asyncio.Event, seconds: float) -> bool:
        """Wait for `event` for at most `seconds`; True if it was set."""
        sleeper, waiter = asyncio.ensure_future(self.sleep(seconds)), asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            waiter.cancel()
        return event.is_set()

    async def retry(self, fn: Callable[[], Any], interval: float = 30, attempts: int | None = None) -> Any:
        """Call `fn()` (returns an awaitable) until it works; only transient failures (unreachable device, timeout)."""
        tried = 0
        while True:
            try:
                return await fn()
            except TRANSIENT as e:
                tried += 1
                if attempts is not None and tried >= attempts:
                    raise
                self.log.warning("%s (attempt %d, retrying in %gs)", e, tried, interval)
                await self.sleep(interval)

    def now(self) -> datetime:
        """Local time (what `daily_at` and schedules use)."""
        return self.hub.now()

    def between(self, start: str, end: str) -> bool:
        """Is the local time within the daily window [start, end)? It may cross midnight."""
        a, b, clock = parse_time(start), parse_time(end), self.now().time()
        return a <= clock < b if a < b else clock >= a or clock < b

    @property
    def connected(self) -> bool | None:
        """Is the link to matterjs-server up right now? (None: no connection tried yet)"""
        return self.hub.connected

    @property
    def has_buzzer(self) -> bool:
        return self.hub.buzzer is not None

    async def notify(self, text: str, key: str | None = None, cooldown: float | None = None) -> bool:
        """Send through the `alerts` channels, under their policy (cooldown, hourly cap). True if it went out; a
        failure is logged, never raised."""
        try:
            return await self.hub.alerts.send(text, key, cooldown)
        except NotifyError as e:
            self.log.error("Could not send notification: %s", e)
            return False

    async def buzz(self, payload: str) -> bool:
        """Send a payload to the TCP buzzer. True if it was delivered; a failure is logged, never raised."""
        if self.hub.buzzer is None:
            self.log.error("No buzzer configured (config: buzzer).")
            return False
        try:
            await self.hub.buzzer.send(payload)
            return True
        except NotifyError as e:
            self.log.error("Buzzer failed: %s", e)
            return False

    def record(self, event: str, **data: Any) -> None:
        """Your own line in the history."""
        self.hub.history.record(event, rule=self.name, **data)

    def report(self, fn: Callable[[], Mapping[str, Any]]) -> None:
        """Add a section to `matter_watchdog status`."""
        self._reports.append(fn)

    # -- lifecycle (used by RuleSet) ---------------------------------------------------------------------

    def activate(self) -> None:
        self.hub.bus.subs.extend(self._subs)
        for label, loop in self._timers:
            self.tasks.start(loop(), label=label)
        for label, fn in self._startup:
            isolate(label, fn, lambda coro, lbl: self.tasks.start(coro, label=lbl))()

    def close(self) -> None:
        self.hub.bus.drop(self)
        self.tasks.cancel_all()

    async def shutdown(self) -> None:
        for label, fn in self._shutdown:
            try:
                if inspect.isawaitable(result := fn()):
                    await asyncio.wait_for(result, 5)
            except Exception as e:  # noqa: BLE001
                log_failure(label, e)
        self.close()

    def report_now(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for fn in self._reports:
            try:
                out.update(fn())
            except Exception:
                self.log.exception("A status report failed")
        return out


class RuleSet:
    """All rule files of a config."""

    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self.rules: list[Rules] = []

    @staticmethod
    def files(cfg: Config) -> list[Path]:
        found = sorted(p for p in cfg.rules_dir.glob("*.py") if not p.name.startswith("_")) if cfg.rules_dir else []
        return [*found, *cfg.rules_files]

    def load(self, cfg: Config) -> list[Rules]:
        """Import every rule file and run its `setup`, with the settings of `cfg`. Nothing is activated; a problem is a SetupError."""
        if cfg.rules_dir and str(cfg.rules_dir) not in sys.path:
            sys.path.insert(0, str(cfg.rules_dir))  # rule files may import helper modules next to them
        loaded = []
        for path in self.files(cfg):
            w = Rules(self.hub, path.stem, cfg.settings)
            try:
                spec = importlib.util.spec_from_file_location(f"matter_watchdog_rules.{path.stem}", path)
                assert spec and spec.loader
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if not callable(getattr(module, "setup", None)):
                    raise SetupError("defines no setup(w)")
                module.setup(w)
            except SetupError as e:
                raise SetupError(f"rule {path.name}: {e}") from None
            except Exception as e:
                raise SetupError(f"rule {path.name}: {type(e).__name__}: {e}") from e
            loaded.append(w)
        return loaded

    def start(self, cfg: Config) -> None:
        self.rules = self.load(cfg)
        for w in self.rules:
            w.activate()

    def reload(self, cfg: Config) -> None:
        """Swap in the rules and settings of `cfg`. If they do not load, nothing changes (SetupError)."""
        new = self.load(cfg)
        for w in self.rules:
            w.close()
        self.rules = new
        for w in new:
            w.activate()
        self.hub.replay()

    def reports(self) -> dict[str, Any]:
        return {w.name: r for w in self.rules if (r := w.report_now())}

    async def shutdown(self) -> None:
        for w in self.rules:
            await w.shutdown()
