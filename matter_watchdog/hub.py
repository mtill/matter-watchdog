"""The hub: devices, their state, the event bus, and the services rules share (state, history, alerts, arbiters).

Events come in from the link (`on_event`, `on_state`), are folded into device state *first*, and are then handed
to subscribers - so a rule always reads state that is up to date."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from .arbiter import Arbiter
from .config import Config, Spec
from .devices import KINDS, Change, Device, Ledger
from .errors import SetupError
from .notify import Alerts, Buzzer, channels_from
from .persist import History, State
from .tasks import Tasks
from .wire import Attr, Avail, Button, Event, Link

log = logging.getLogger("matter_watchdog")


@dataclass(slots=True)
class Sub:
    kind: str  # change | attr | availability | button | connection
    call: Callable[[Any], None]  # filters and runs one handler; never raises
    owner: object
    label: str


class Bus:
    def __init__(self) -> None:
        self.subs: list[Sub] = []

    def drop(self, owner: object) -> None:
        self.subs = [s for s in self.subs if s.owner is not owner]

    def emit(self, kind: str, event: Any) -> None:
        for sub in [s for s in self.subs if s.kind == kind]:
            sub.call(event)


class Hub:
    def __init__(self, cfg: Config, link: Link | None = None, *, now: Callable[[], datetime] = datetime.now,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, persist: bool = True) -> None:
        """`persist=False` (one-shot CLI commands): keep rule state in memory and write no history."""
        self.cfg, self.link, self.now, self.sleep = cfg, link or Link(cfg.url), now, sleep
        self.state = State(cfg.state_file if persist else None)
        self.history = History(cfg.history_file if persist else None, now)
        self.alerts = Alerts(channels_from(cfg.alerts), now, record=self.history.record,
                             cooldown=cfg.alerts.get("repeat_cooldown_seconds", 60),
                             max_per_hour=cfg.alerts.get("max_messages_per_hour", 30))
        self.buzzer = Buzzer(*cfg.buzzer) if cfg.buzzer else None
        self.ledger, self.bus, self.tasks = Ledger(), Bus(), Tasks()  # the tasks are the arbiters': they outlive a rule reload
        self.devices: dict[int, Device] = {}
        self.arbiters: dict[int, Arbiter] = {}
        self.available: dict[int, bool] = {}
        self.connected: bool | None = None  # None: no connection tried yet
        self.ready = asyncio.Event()  # set when the first full state has arrived
        self._routes: dict[tuple[int, int, int], list[tuple[Device, str]]] = {}
        self._last_button: dict[int, int] = {}
        for spec in cfg.devices.values():
            self._add(spec)

    # -- devices -----------------------------------------------------------------------------------

    def _add(self, spec: Spec) -> Device:
        device = KINDS[spec.kind](spec.node, spec.name, self.link, self.ledger, spec.endpoint, **spec.options)
        self.devices[spec.node] = device
        for field, f in device.fields.items():
            self._routes.setdefault((spec.node, f.cluster, f.attr), []).append((device, field))
        return device

    def device(self, kind: str, node: int, name: str | None = None) -> Device:
        """A configured device. Contact sensors need no config: any node id works."""
        if (device := self.devices.get(node)) is None:
            if kind != "sensor":
                known = ", ".join(map(str, self.cfg.of_kind(kind))) or "none"
                raise SetupError(f"node {node} is not in the config's {kind}s (configured: {known})")
            device = self._add(Spec("sensor", node, name or f"sensor {node}", None))
        if device.kind != kind:
            raise SetupError(f"node {node} is a {device.kind}, not a {kind}")
        return device

    def arbiter(self, device: Device) -> Arbiter:
        """The one arbiter of a device, shared by every rule file (that is its point)."""
        if device.node not in self.arbiters:
            self.arbiters[device.node] = Arbiter(self, device)
        return self.arbiters[device.node]

    # -- events in (from the link) -------------------------------------------------------------------

    def on_event(self, event: Event) -> None:
        try:
            if isinstance(event, Attr):
                for device, field in self._routes.get((event.node, event.cluster, event.attr), ()):
                    if change := device.take(event, field):
                        self._changed(change)
                self.bus.emit("attr", event)
            elif isinstance(event, Avail):
                if self.available.get(event.node) != event.available:
                    self.history.record("availability", device=self._name(event.node), node=event.node, available=event.available)
                self.available[event.node] = event.available
                self.bus.emit("availability", event)
            elif isinstance(event, Button):
                if event.number is not None:  # a device numbers its events upwards: an old one is a replay
                    if event.number <= self._last_button.get(event.node, -1):
                        return
                    self._last_button[event.node] = event.number
                self.bus.emit("button", event)
        except Exception:
            log.exception("Could not process %r", event)

    def on_state(self, up: bool) -> None:
        self.connected = up
        self.history.record("connection", connected=up)
        if up:
            self.ready.set()
        self.bus.emit("connection", up)

    def _changed(self, change: Change) -> None:
        device, field = change.device, change.field
        source = "rule" if self.ledger.consume(device.node, field, change.new) else "external"
        change = replace(change, source=source)
        log.log(logging.INFO if field in getattr(device, "TRACE", ()) and not change.snapshot else logging.DEBUG,
                "%s: %s %s -> %s", device.name, field, change.old, change.new)
        if field not in device.QUIET and not (change.snapshot and change.old is None):
            self.history.record("change", device=device.name, node=device.node, kind=device.kind, field=field,
                                old=change.old, new=change.new, source=source)
        self.bus.emit("change", change)

    def replay(self) -> None:
        """Tell (new) subscribers where everything stands, as a state re-sync (`snapshot=True`)."""
        for device in list(self.devices.values()):
            for field, value in list(device.v.items()):
                self.bus.emit("change", Change(device, field, None, value, snapshot=True))

    def _name(self, node: int) -> str:
        return self.devices[node].name if node in self.devices else f"node {node}"

    # -- what the status file shows ------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "time": self.now().isoformat(timespec="seconds"),
            "connected": self.connected,
            "devices": {str(n): {"kind": d.kind, "name": d.name, "available": self.available.get(n), "summary": d.summary(),
                                 "values": {k: v for k, v in d.v.items() if v is not None}} for n, d in self.devices.items()},
            "arbiters": {a.name: a.status() for a in self.arbiters.values()},
        }

    async def aclose(self) -> None:
        await self.tasks.aclose()
        self.history.close()
