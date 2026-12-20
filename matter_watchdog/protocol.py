"""Decoding/encoding of matterjs-server websocket messages.

All knowledge of the wire format lives here, so a protocol change touches exactly one file.
The server follows the python-matter-server contract:

* attribute_updated: {"event": "attribute_updated", "data": [node_id, "ep/cluster/attr", value]}
* node_event: {"event": "node_event", "data": {"node_id", "endpoint_id", "cluster_id", "event_id",
  "event_number", "data": {...event fields...}}} - e.g. button presses (Switch cluster)
* node_added / node_updated: {"event": ..., "data": <node>} where a node is
  {"node_id": ..., "available": bool, "attributes": {"ep/cluster/attr": value, ...}, ...}
* the result of `start_listening` / `get_nodes` is a list of such nodes.

After a server restart a node is "unavailable" until its first report; the reported values
then arrive inside a node_updated, NOT as attribute_updated - so full nodes are handled too.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, TypeGuard

BOOLEAN_STATE_CLUSTER = 0x0045  # contact sensors: attribute 0 = StateValue
THERMOSTAT_CLUSTER = 0x0201
ONOFF_CLUSTER = 0x0006
LEVEL_CONTROL_CLUSTER = 0x0008
COLOR_CONTROL_CLUSTER = 0x0300
SWITCH_CLUSTER = 0x003B  # buttons / remotes ("Generic Switch")
ELECTRICAL_POWER_CLUSTER = 0x0090  # plugs: voltage, current, power
ELECTRICAL_ENERGY_CLUSTER = 0x0091  # plugs: cumulative energy
POWER_SOURCE_CLUSTER = 0x002F  # battery devices: 0x0C percent remaining (x2), 0x0E charge level, 0x0F replace
LIGHT_CLUSTERS = frozenset({ONOFF_CLUSTER, LEVEL_CONTROL_CLUSTER, COLOR_CONTROL_CLUSTER})
# attributes of these clusters become AttributeUpdates (everything else is ignored)
DEVICE_CLUSTERS = LIGHT_CLUSTERS | {
    THERMOSTAT_CLUSTER,
    ELECTRICAL_POWER_CLUSTER,
    ELECTRICAL_ENERGY_CLUSTER,
    POWER_SOURCE_CLUSTER,
}

# Switch cluster event ids
SWITCH_LATCHED = 0
INITIAL_PRESS = 1
LONG_PRESS = 2
SHORT_RELEASE = 3
LONG_RELEASE = 4
MULTI_PRESS_ONGOING = 5
MULTI_PRESS_COMPLETE = 6
SWITCH_EVENT_NAMES = {
    SWITCH_LATCHED: "SwitchLatched",
    INITIAL_PRESS: "InitialPress",
    LONG_PRESS: "LongPress",
    SHORT_RELEASE: "ShortRelease",
    LONG_RELEASE: "LongRelease",
    MULTI_PRESS_ONGOING: "MultiPressOngoing",
    MULTI_PRESS_COMPLETE: "MultiPressComplete",
}

_PATH = re.compile(r"^(\d+)/(\d+)/(\d+)$")


@dataclass(frozen=True, slots=True)
class SensorEvent:
    node_id: int
    is_closed: bool  # contact sensor boolean state: True = closed, False = open
    snapshot: bool = False  # True if derived from a full node dump, not a live change


@dataclass(frozen=True, slots=True)
class AttributeUpdate:
    node_id: int
    endpoint: int
    cluster: int
    attribute: int
    value: Any


@dataclass(frozen=True, slots=True)
class NodeAvailability:
    node_id: int
    available: bool


@dataclass(frozen=True, slots=True)
class SwitchEvent:
    """A button event (Switch cluster) from a remote."""

    node_id: int
    endpoint: int
    event: int  # one of the event ids above
    count: int | None = None  # presses counted: so far (MultiPressOngoing) / in total (MultiPressComplete)
    number: int | None = None  # the device's event number (increases per node) - used to drop replays


Event = SensorEvent | AttributeUpdate | NodeAvailability | SwitchEvent


def decode(message: str | bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(message)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def build_request(message_id: str, command: str, args: dict[str, Any] | None = None) -> str:
    request: dict[str, Any] = {"message_id": message_id, "command": command}
    if args is not None:
        request["args"] = args
    return json.dumps(request)


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _from_attribute(node_id: int, path: str, value: Any, *, snapshot: bool) -> Event | None:
    """Map one attribute to the event we care about, or None."""
    match = _PATH.match(path)
    if match is None:
        return None
    endpoint, cluster, attribute = (int(g) for g in match.groups())
    if (cluster, attribute) == (BOOLEAN_STATE_CLUSTER, 0):
        return SensorEvent(node_id, value, snapshot) if isinstance(value, bool) else None
    if cluster in DEVICE_CLUSTERS:
        return AttributeUpdate(node_id, endpoint, cluster, attribute, value)
    return None


def _events_from_node(node: dict[str, Any], *, snapshot: bool) -> list[Event]:
    """A node's availability, and - if it is reachable - its current attribute values."""
    node_id = node.get("node_id")
    if not _is_int(node_id):
        return []
    events: list[Event] = []
    available = node.get("available")
    if isinstance(available, bool):
        events.append(NodeAvailability(node_id, available))
        if not available:
            return events  # the cached values of an unreachable node are stale: don't act on them
    attributes = node.get("attributes")
    if isinstance(attributes, dict):
        for path, value in attributes.items():
            if isinstance(path, str) and (event := _from_attribute(node_id, path, value, snapshot=snapshot)):
                events.append(event)
    return events


def _switch_event(payload: dict[str, Any]) -> SwitchEvent | None:
    node_id, endpoint = payload.get("node_id"), payload.get("endpoint_id")
    event_id, number = payload.get("event_id"), payload.get("event_number")
    if payload.get("cluster_id") != SWITCH_CLUSTER:
        return None
    if not (_is_int(node_id) and _is_int(endpoint) and _is_int(event_id)):
        return None
    count = None
    fields = payload.get("data")
    if isinstance(fields, dict):
        for key in ("totalNumberOfPressesCounted", "currentNumberOfPressesCounted"):
            if _is_int(fields.get(key)):
                count = fields[key]
                break
    return SwitchEvent(node_id, endpoint, event_id, count, number if _is_int(number) else None)


def _legacy_sensor_event(data: dict[str, Any]) -> SensorEvent | None:
    """Tolerant fallback for frames that don't carry an attribute path."""
    payload = data.get("data")
    node_id = payload[0] if isinstance(payload, list) and payload else None
    state = data.get("value")

    if isinstance(payload, dict):
        node_id = payload.get("node_id", node_id)
        state = payload.get("value", state)
    elif isinstance(payload, list):
        for item in payload[1:]:
            if isinstance(item, dict):
                state = item.get("value", state)
            elif isinstance(item, bool):
                state = item

    if not _is_int(node_id) or not isinstance(state, bool):
        return None
    return SensorEvent(node_id, state)


def _is_attribute_payload(payload: Any) -> TypeGuard[list[Any]]:
    """`[node_id, "endpoint/cluster/attribute", value]`"""
    return (
        isinstance(payload, list)
        and len(payload) == 3
        and _is_int(payload[0])
        and isinstance(payload[1], str)
        and _PATH.match(payload[1]) is not None
    )


def events_from_frame(data: dict[str, Any]) -> list[Event]:
    """Events carried by a pushed (non-response) frame."""
    name, payload = data.get("event"), data.get("data")
    if name in ("node_added", "node_updated") and isinstance(payload, dict):
        return _events_from_node(payload, snapshot=True)
    if name == "node_event":
        switch_event = _switch_event(payload) if isinstance(payload, dict) else None
        return [switch_event] if switch_event else []
    if name == "attribute_updated" and _is_attribute_payload(payload):
        # A well-formed attribute update never falls through to the tolerant parser below: a stray
        # boolean attribute (OnOff, ...) must not be mistaken for a door sensor.
        update = _from_attribute(payload[0], payload[1], payload[2], snapshot=False)
        return [update] if update else []

    legacy = _legacy_sensor_event(data)
    return [legacy] if legacy else []


def events_from_snapshot(result: Any) -> list[Event]:
    """Events for the current state of every node (`start_listening`, `get_nodes`)."""
    if not isinstance(result, list):
        return []
    return [
        event for node in result if isinstance(node, dict) for event in _events_from_node(node, snapshot=True)
    ]
