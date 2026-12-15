"""Routes events to their handlers and keeps the daemon alive when one of them fails.

A watchdog must not die because of a bug in one handler (or one odd message):
every handler call is isolated, failures are logged with a traceback, and the
other handlers still see the event.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from .protocol import AttributeUpdate, Event, NodeAvailability, SensorEvent, SwitchEvent

log = logging.getLogger(__name__)


class EventDispatcher:
    def __init__(
        self,
        *,
        sensor_handlers: Sequence[Callable[[SensorEvent], Any]] = (),
        attribute_handlers: Sequence[Callable[[AttributeUpdate], Any]] = (),
        availability_handlers: Sequence[Callable[[NodeAvailability], Any]] = (),
        switch_handlers: Sequence[Callable[[SwitchEvent], Any]] = (),
        connection_handlers: Sequence[Callable[[bool], Any]] = (),
    ) -> None:
        self._by_type: dict[type, Sequence[Callable[[Any], Any]]] = {
            SensorEvent: sensor_handlers,
            AttributeUpdate: attribute_handlers,
            NodeAvailability: availability_handlers,
            SwitchEvent: switch_handlers,
        }
        self._connection_handlers = connection_handlers

    def dispatch(self, event: Event) -> None:
        self._call_all(self._by_type.get(type(event), ()), event)

    def dispatch_connection(self, connected: bool) -> None:
        """Websocket up/down transitions."""
        self._call_all(self._connection_handlers, connected)

    @staticmethod
    def _call_all(handlers: Sequence[Callable[[Any], Any]], argument: Any) -> None:
        for handler in handlers:
            try:
                handler(argument)
            except Exception:
                log.exception("Handler %s failed for %r; continuing.", _name(handler), argument)


def _name(handler: Callable[..., Any]) -> str:
    owner = getattr(handler, "__self__", None)
    return f"{type(owner).__name__}.{handler.__name__}" if owner else getattr(handler, "__name__", "?")
