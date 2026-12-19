"""Shared base of the per-device state trackers (thermostats, lights, plugs).

A tracker folds `AttributeUpdate`s of its configured devices into one immutable state object per
node. A subclass only declares which (cluster, attribute) maps to which state field - and how to
convert the raw value - and may react to a change in `_changed`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, Generic, Protocol, TypeVar

from .protocol import AttributeUpdate

log = logging.getLogger(__name__)

# (cluster, attribute) -> (state field, converter). Converters raise ValueError for a bad value.
FieldSpecs = Mapping[tuple[int, int], tuple[str, Callable[[Any], Any]]]


class TrackedDevice(Protocol):
    @property
    def node_id(self) -> int: ...
    @property
    def endpoint(self) -> int: ...
    @property
    def label(self) -> str: ...


class TrackedState(Protocol):
    @property
    def node_id(self) -> int: ...


D = TypeVar("D", bound=TrackedDevice)
S = TypeVar("S", bound=TrackedState)


def optional_bool(value: Any) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"not a boolean: {value!r}")


def optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"not an integer: {value!r}")
    return value


def optional_number(value: Any) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"not a number: {value!r}")
    return value


class FieldTracker(Generic[D, S]):
    def __init__(self, devices: Mapping[int, D], state_type: Callable[[int], S], fields: FieldSpecs) -> None:
        self._devices = devices
        self._new_state = state_type
        self._fields = fields
        self._states: dict[int, S] = {}
        self._listeners: list[Callable[[D, str, Any, Any], None]] = []

    def add_listener(self, listener: Callable[[D, str, Any, Any], None]) -> None:
        """`listener(device, field, old, new)` is called after every change (used by the Python rules)."""
        self._listeners.append(listener)

    def state(self, node_id: int) -> S | None:
        return self._states.get(node_id)

    def handle_event(self, update: AttributeUpdate) -> None:
        device = self._devices.get(update.node_id)
        spec = self._fields.get((update.cluster, update.attribute))
        if device is None or update.endpoint != device.endpoint or spec is None:
            return
        field, convert = spec
        try:
            value = convert(update.value)
        except ValueError as e:
            log.debug("Ignoring %s update for %s: %s", field, device.label, e)
            return
        state = self._states.get(device.node_id) or self._new_state(device.node_id)
        old = getattr(state, field)
        if old == value:
            return
        self._states[device.node_id] = replace(state, **{field: value})  # type: ignore[type-var]
        self._changed(device, field, old, value)
        for listener in self._listeners:
            try:
                listener(device, field, old, value)
            except Exception:
                log.exception("Change listener failed for %s.%s", device.label, field)

    def _changed(self, device: D, field: str, old: Any, value: Any) -> None:
        """Called after a field of `device` changed from `old` to `value`."""
