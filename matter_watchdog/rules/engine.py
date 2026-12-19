"""The rule engine: routes daemon events to the handlers registered by the Python rule files.

`RuleEngine` owns the subscriptions, device handles, timers, background tasks, arbiters and the persistent
state; the daemon feeds it the same events the built-in controllers get. What a rule file sees is `Rules`
(api.py). Every handler call is isolated: an exception (or a failing coroutine) is logged and never reaches
the daemon or the other rules. A handler may be a plain function or a coroutine function; coroutines run as
background tasks, so a slow handler never blocks event processing.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
from collections.abc import Awaitable, Callable, Hashable, Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Any

from ..config import Config
from ..errors import MatterError
from ..history import History
from ..lights import LightError, LightService, LightTracker
from ..notifier import NotificationError, NotificationManager, Notifier
from ..plugs import PlugError, PlugService, PlugTracker
from ..protocol import AttributeUpdate, NodeAvailability, SensorEvent, SwitchEvent
from ..state_store import StateFile
from ..tasks import KeyedTasks
from ..thermostat import ThermostatError, ThermostatService, ThermostatTracker
from .api import Rules
from .arbiter import Arbiter, arbiter_for
from .devices import LightHandle, PlugHandle, RuleError, SensorHandle, ThermostatHandle
from .ledger import WriteLedger
from .model import (
    STATE_SECTION,
    Change,
    RuleState,
    Sub,
    T,
    Timer,
    due_between,
)
from .reload import reload_rules
from .status import StatusWriter, build_status

log = logging.getLogger(__name__)

# Failures that are expected in operation (device unreachable, command rejected): logged without traceback.
_EXPECTED = (MatterError, OSError, ThermostatError, LightError, PlugError, NotificationError, RuleError)
_NOT_RECORDED = frozenset({"power_w", "voltage_v", "current_a", "energy_kwh"})  # measurements: too chatty for history


class RuleEngine:
    def __init__(
        self,
        config: Config,
        *,
        thermostats: tuple[ThermostatService, ThermostatTracker],
        lights: tuple[LightService, LightTracker],
        plugs: tuple[PlugService, PlugTracker],
        state_file: StateFile,
        alert_notifier: Notifier | None = None,
        buzzer: Notifier | None = None,
        history: History | None = None,
        now: Callable[[], datetime] = datetime.now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        poll_interval: float = 30.0,
        listen: bool = True,
    ) -> None:
        self._args: dict[str, Any] = {  # to build a throw-away twin that validates a reload
            "thermostats": thermostats, "lights": lights, "plugs": plugs, "state_file": state_file,
            "alert_notifier": alert_notifier, "buzzer": buzzer, "history": history, "now": now,
            "sleep": sleep, "poll_interval": poll_interval,
        }  # fmt: skip
        self.history = history if history is not None else History(None)
        self.ledger = WriteLedger(now)
        self.alerts: NotificationManager | None = None
        if alert_notifier is not None:
            policy = config.alert_policy
            self.alerts = NotificationManager(
                alert_notifier,
                now=now,
                cooldown_seconds=policy.cooldown_seconds,
                max_per_hour=policy.max_per_hour,
                record=lambda event, data: self.history.record(event, **data),
            )
        self._status_writer = StatusWriter(self)
        self._available: dict[int, bool] = {}
        self._connected: bool | None = None
        self._status_providers: dict[str, list[Callable[[], Mapping[str, Any]]]] = {}
        self.config = config
        self.settings: Mapping[str, Any] = MappingProxyType(dict(config.rules.settings) if config.rules else {})
        self.alert_notifier, self.buzzer = alert_notifier, buzzer
        self.now, self._sleep, self._poll = now, sleep, poll_interval
        self._thermostat_parts, self._light_parts, self._plug_parts = thermostats, lights, plugs
        self._store = state_file
        raw = state_file.section(STATE_SECTION)
        self._state: dict[str, dict[str, Any]] = {k: v for k, v in raw.items() if isinstance(v, dict)}

        self._subs: dict[str, list[Sub]] = {
            k: [] for k in ("sensor", "open", "close", "attribute", "availability", "switch", "connection", "change")
        }
        self._timers: list[Timer] = []
        self._startup: list[Sub] = []
        self._shutdown: list[Sub] = []
        self._tasks: KeyedTasks[Hashable] = KeyedTasks()
        self._ids = itertools.count()
        self._open: dict[int, bool] = {}  # every contact sensor seen: node id -> is open
        self._last_number: dict[int, int] = {}  # per remote: last event number (replay filter)
        self._handles: dict[tuple[str, int], Any] = {}
        self._arbiters: dict[tuple[str, int], Arbiter] = {}
        self.modules: list[str] = []

        if listen:
            for kind, tracker in (("thermostat", thermostats[1]), ("light", lights[1]), ("plug", plugs[1])):
                tracker.add_listener(self._tracker_listener(kind))  # type: ignore[arg-type]

    # -- registration (used by Rules) ---------------------------------------------

    def subscribe(self, kind: str, sub: Sub) -> None:
        self._subs[kind].append(sub)

    def add_timer(self, timer: Timer) -> None:
        self._timers.append(timer)

    def state_for(self, namespace: str) -> RuleState:
        return RuleState(self._store, self._state, namespace)

    def sensor(self, node_id: int, name: str | None = None) -> SensorHandle:
        label = name or self.config.names.get(node_id) or f"sensor {node_id}"
        return self._handle("sensor", node_id, lambda: SensorHandle(node_id, label, self._open))

    def thermostat(self, node_id: int) -> ThermostatHandle:
        cfg = self._device(self.config.thermostats, node_id, "thermostats")
        service, tracker = self._thermostat_parts
        return self._handle("thermostat", node_id, lambda: ThermostatHandle(node_id, cfg.name, service, tracker, self.ledger))

    def light(self, node_id: int) -> LightHandle:
        cfg = self._device(self.config.lights, node_id, "lights")
        service, tracker = self._light_parts
        return self._handle("light", node_id, lambda: LightHandle(node_id, cfg.name, service, tracker, self.ledger))

    def plug(self, node_id: int) -> PlugHandle:
        cfg = self._device(self.config.plugs, node_id, "plugs")
        service, tracker = self._plug_parts
        return self._handle("plug", node_id, lambda: PlugHandle(node_id, cfg.name, service, tracker, self.ledger))

    def inventory(self, kind: str) -> tuple[int, ...]:
        """Node ids of every configured device of this kind (sensor, thermostat, light, plug, remote)."""
        groups = {
            "sensor": self.config.sensors,
            "thermostat": self.config.thermostats,
            "light": self.config.lights,
            "plug": self.config.plugs,
            "remote": self.config.remotes,
        }
        if kind not in groups:
            raise RuleError(f"inventory(): unknown kind {kind!r} (one of {', '.join(groups)}).")
        return tuple(groups[kind])

    def arbiter(self, device: ThermostatHandle | LightHandle | PlugHandle) -> Arbiter:
        """The one arbiter of a device, shared by every rule file (that is its point)."""
        key = (device.kind, device.node_id)
        if key not in self._arbiters:
            self._arbiters[key] = arbiter_for(Rules(self, "_arbiters"), device)  # own task / state namespace
        return self._arbiters[key]

    def _handle(self, kind: str, node_id: int, make: Callable[[], T]) -> T:
        key = (kind, node_id)
        if key not in self._handles:
            self._handles[key] = make()
        return self._handles[key]  # type: ignore[no-any-return]

    @staticmethod
    def _device(devices: Mapping[int, Any], node_id: int, section: str) -> Any:
        if node_id not in devices:
            known = ", ".join(str(i) for i in devices) or "none"
            raise RuleError(f"node {node_id} is not in the config's '{section}' (configured: {known}).")
        return devices[node_id]

    # -- events in (called by the daemon's dispatcher) ----------------------------

    def handle_sensor(self, event: SensorEvent) -> None:
        previous = self._open.get(event.node_id)
        self._open[event.node_id] = not event.is_closed
        if (previous is None and not event.snapshot) or (previous is not None and previous == event.is_closed):
            self.history.record(
                "sensor", device=self.config.names.get(event.node_id, f"sensor {event.node_id}"),
                node=event.node_id, state="closed" if event.is_closed else "open",
            )  # fmt: skip
        self._fire("sensor", event)
        if previous is None or previous == event.is_closed:  # first report, or a real change
            self._fire("close" if event.is_closed else "open", event)

    def handle_attribute(self, event: AttributeUpdate) -> None:
        self._fire("attribute", event)

    def handle_availability(self, event: NodeAvailability) -> None:
        if self._available.get(event.node_id) != event.available:
            self.history.record(
                "availability", device=self.config.names.get(event.node_id, f"node {event.node_id}"),
                node=event.node_id, available=event.available,
            )  # fmt: skip
        self._available[event.node_id] = event.available
        self._fire("availability", event)

    def handle_connection(self, connected: bool) -> None:
        self._connected = connected
        self.history.record("connection", connected=connected)
        self._fire("connection", connected)

    def handle_switch(self, event: SwitchEvent) -> None:
        if event.number is not None:  # a device numbers its events upwards; an old one is a replay
            last = self._last_number.get(event.node_id)
            if last is not None and event.number <= last:
                return
            self._last_number[event.node_id] = event.number
        self._fire("switch", event)

    def _tracker_listener(self, kind: str) -> Callable[[Any, str, Any, Any], None]:
        def listener(device: Any, field: str, old: Any, new: Any) -> None:
            source = "rule" if self.ledger.consume(kind, device.node_id, field, new) else "external"
            if field not in _NOT_RECORDED:
                self.history.record(
                    "change", device=device.name, node=device.node_id, kind=kind, field=field,
                    old=old, new=new, source=source,
                )  # fmt: skip
            self._fire("change", Change(device.node_id, device.name, kind, field, old, new, source))

        return listener

    # -- running handlers -------------------------------------------------------------

    def _fire(self, kind: str, argument: Any) -> None:
        for sub in list(self._subs[kind]):
            try:
                matches = sub.match(argument)
            except Exception:
                log.exception("%s: filter of @%s failed for %r", sub.label, sub.decorator, argument)
                continue
            if matches:
                self.invoke(sub, (argument,))

    def invoke(self, sub: Sub, args: tuple[Any, ...]) -> None:
        """Call a handler; a coroutine becomes a background task. Never raises."""
        try:
            result = sub.fn(*args)
            if inspect.isawaitable(result):
                self._start(("handler", next(self._ids)), sub.label, result)
        except _EXPECTED as e:
            log.error("%s failed: %s", sub.label, e)
        except Exception:
            log.exception("%s failed for %r", sub.label, args)

    def _start(self, key: Hashable, label: str, awaitable: Awaitable[Any]) -> asyncio.Task[None]:
        task = self._tasks.start(key, self._guard(label, awaitable))
        if inspect.iscoroutine(awaitable):  # cancelled before its first step: close it, no "never awaited" noise
            task.add_done_callback(lambda t: awaitable.close() if t.cancelled() else None)
        return task

    @staticmethod
    async def _guard(label: str, awaitable: Awaitable[Any]) -> None:
        try:
            await awaitable
        except asyncio.CancelledError:
            raise
        except _EXPECTED as e:
            log.error("%s failed: %s", label, e)
        except Exception:
            log.exception("%s failed unexpectedly", label)

    def start_task(self, source: str, key: Hashable, coro: Awaitable[Any]) -> asyncio.Task[None]:
        """A keyed background task of a rule file; a task with the same key is replaced."""
        return self._start(("user", source, key), f"{source}: task {key!r}", coro)

    def cancel_task(self, source: str, key: Hashable) -> bool:
        return self._tasks.cancel(("user", source, key))

    def has_task(self, source: str, key: Hashable) -> bool:
        return ("user", source, key) in self._tasks

    # -- lifecycle ---------------------------------------------------------------------

    def start(self) -> None:
        self._start_rules()
        if self.config.status_file is not None:
            self._tasks.start(("status",), self._status_writer.run())

    def _start_rules(self) -> None:
        for number, timer in enumerate(self._timers):
            runner = self._run_every(timer) if timer.seconds is not None else self._run_daily(timer)
            self._tasks.start(("timer", number), runner)
        for sub in self._startup:
            self.invoke(sub, ())

    # -- what status.py and reload.py need, as a small public surface ------------------------------------------

    @property
    def connected(self) -> bool | None:
        return self._connected

    def is_open(self, node_id: int) -> bool | None:
        """A contact sensor's last known state (True = open)."""
        return self._open.get(node_id)

    def is_available(self, node_id: int) -> bool | None:
        return self._available.get(node_id)

    @property
    def arbiters(self) -> Mapping[tuple[str, int], Arbiter]:
        return self._arbiters

    @property
    def reports(self) -> Mapping[str, list[Callable[[], Mapping[str, Any]]]]:
        """What the rule files registered with `w.report(...)`, by rule."""
        return self._status_providers

    def sleep(self, seconds: float) -> Awaitable[None]:
        return self._sleep(seconds)

    def twin(self, config: Config) -> RuleEngine:
        """A throw-away copy that does nothing (no listeners, no state, no notifications): to see whether
        new rules load before they replace the running ones."""
        args: dict[str, Any] = {
            **self._args, "state_file": StateFile(None), "history": None, "alert_notifier": None, "buzzer": None,
        }  # fmt: skip
        return RuleEngine(config, listen=False, **args)

    def clear_rules(self) -> None:
        """Forget every handler, timer and task of the rule files (the arbiters' tasks and the status writer stay)."""
        for key in self._tasks.keys():
            if key == ("status",) or (isinstance(key, tuple) and key[:2] == ("user", "_arbiters")):
                continue
            self._tasks.cancel(key)
        for subs in self._subs.values():
            subs.clear()
        self._timers.clear()
        self._startup.clear()
        self._shutdown.clear()
        self._status_providers.clear()
        self.modules = []

    def replay_sensors(self) -> None:
        """Tell the (new) handlers where every sensor stands, as a state re-sync (`snapshot=True`)."""
        for node_id, is_open in list(self._open.items()):
            event = SensorEvent(node_id, not is_open, snapshot=True)
            self._fire("sensor", event)
            self._fire("open" if is_open else "close", event)

    def start_rules(self) -> None:
        """Start the timers and run the `on_startup` handlers of the loaded rule files."""
        self._start_rules()

    def reload(self, new: Config) -> list[str]:
        """Swap in the rule files / settings of `new` (see reload.py); raises RulesError and changes nothing
        if they do not load."""
        return reload_rules(self, new)

    # -- status (see status.py) -----------------------------------------------------------------------------

    def add_status(self, rule: str, provider: Callable[[], Mapping[str, Any]]) -> None:
        self._status_providers.setdefault(rule, []).append(provider)

    def status(self) -> dict[str, Any]:
        return build_status(self)

    def write_status(self) -> None:
        self._status_writer.write(force=True)

    async def aclose(self) -> None:
        for sub in self._shutdown:  # cleanup only: the connection is already gone
            try:
                result = sub.fn()
                if inspect.isawaitable(result):
                    await asyncio.wait_for(result, 5)
            except Exception:
                log.exception("%s failed during shutdown", sub.label)
        await self._tasks.aclose()
        self.history.close()

    async def _run_every(self, timer: Timer) -> None:
        assert timer.seconds is not None
        while True:
            await self._sleep(timer.seconds)
            await self._call_inline(timer.sub)

    async def _run_daily(self, timer: Timer) -> None:
        last = self.now()
        while True:
            await self._sleep(self._poll)
            now = self.now()
            if due_between(timer.times, timer.weekdays, last, now):
                await self._call_inline(timer.sub)
            last = now

    async def _call_inline(self, sub: Sub) -> None:
        """A timer's handler runs inside the timer task (one run at a time); failures never end the timer."""
        try:
            result = sub.fn()
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except _EXPECTED as e:
            log.error("%s failed: %s", sub.label, e)
        except Exception:
            log.exception("%s failed unexpectedly", sub.label)

    def describe(self) -> list[str]:
        """One line per registered handler / timer (for `rules check`)."""
        lines = [
            f"{sub.label}  @{sub.decorator}"
            for kind in self._subs.values()
            for sub in kind
            if not sub.source.startswith("_")
        ]
        lines += [f"{t.sub.label}  @{t.sub.decorator}" for t in self._timers]
        lines += [f"{s.label}  @on_startup" for s in self._startup if not s.source.startswith("_")]
        lines += [f"{s.label}  @on_shutdown" for s in self._shutdown]
        return sorted(lines)

