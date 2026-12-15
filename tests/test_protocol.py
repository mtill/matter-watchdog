import json

from helpers import parse_frame
from matter_watchdog.protocol import (
    AttributeUpdate,
    NodeAvailability,
    SensorEvent,
    events_from_snapshot,
)


def frame(node, path, value):
    return json.dumps({"event": "attribute_updated", "data": [node, path, value]})


def test_contact_sensor_attribute_update():
    assert parse_frame(frame(5, "1/69/0", False)) == [SensorEvent(5, False)]
    assert parse_frame(frame(5, "1/69/0", True)) == [SensorEvent(5, True)]


def test_other_boolean_attributes_do_not_trigger_sensor_events():
    # e.g. OnOff (cluster 6) on the same node must not be read as a door state ...
    events = parse_frame(frame(5, "1/6/0", False))
    assert events == [AttributeUpdate(5, 1, 6, 0, False)]          # ... it is a light attribute
    assert not any(isinstance(e, SensorEvent) for e in events)
    assert parse_frame(frame(5, "1/40/3", True)) == []              # unrelated clusters are still dropped


def test_thermostat_attribute_update():
    assert parse_frame(frame(21, "1/513/18", 2050)) == [AttributeUpdate(21, 1, 513, 18, 2050)]
    assert parse_frame(frame(21, "1/513/0", None)) == [AttributeUpdate(21, 1, 513, 0, None)]


def test_legacy_shapes_still_supported():
    assert parse_frame(json.dumps({"data": {"node_id": 5, "value": False}})) == [SensorEvent(5, False)]
    assert parse_frame(json.dumps({"data": [7, {"value": True}]})) == [SensorEvent(7, True)]
    assert parse_frame(json.dumps({"data": [7, "path", False]})) == [SensorEvent(7, False)]
    assert parse_frame(json.dumps({"data": [3], "value": True})) == [SensorEvent(3, True)]


def test_garbage_is_ignored():
    for msg in ["not json", "[]", "{}", json.dumps({"data": [[1], {"value": True}]}),
                json.dumps({"data": {"node_id": 1, "value": 1}}), frame(1, "bad-path", 1)]:
        assert parse_frame(msg) == []


def test_snapshot():
    result = [
        {"node_id": 12, "attributes": {"1/69/0": True, "0/40/1": "IKEA"}},
        {"node_id": 21, "attributes": {"1/513/0": 2150, "1/513/18": 2000, "1/6/0": True}},
        {"node_id": "bad"},
        "junk",
    ]
    events = events_from_snapshot(result)
    assert SensorEvent(12, True, snapshot=True) in events
    assert AttributeUpdate(21, 1, 513, 0, 2150) in events
    assert AttributeUpdate(21, 1, 6, 0, True) in events             # OnOff is a light attribute now
    assert len(events) == 4 and not [e for e in events if isinstance(e, SensorEvent) and e.node_id == 21]
    assert events_from_snapshot(None) == []


# ---------------------------------------------------------------- availability / full node frames

def node_frame(event, node_id, available, attributes=None):
    node = {"node_id": node_id, "available": available, "attributes": attributes or {}}
    return json.dumps({"event": event, "data": node})


def test_node_updated_reports_availability():
    assert parse_frame(node_frame("node_updated", 12, False)) == [NodeAvailability(12, False)]
    assert parse_frame(node_frame("node_updated", 12, True)) == [NodeAvailability(12, True)]
    assert parse_frame(node_frame("node_added", 12, True)) == [NodeAvailability(12, True)]


def test_node_updated_carries_the_first_reported_values_after_a_server_restart():
    """matterjs-server sends first-report values inside node_updated, not as attribute_updated."""
    frame = node_frame("node_updated", 12, True, {"1/69/0": False, "1/6/0": True, "0/40/1": "IKEA"})
    assert parse_frame(frame) == [
        NodeAvailability(12, True), SensorEvent(12, False, snapshot=True), AttributeUpdate(12, 1, 6, 0, True),
    ]                                                    # (OnOff is a light attribute, never a door state)
    frame = node_frame("node_updated", 21, True, {"1/513/0": 2150})
    assert parse_frame(frame) == [NodeAvailability(21, True), AttributeUpdate(21, 1, 513, 0, 2150)]


def test_stale_values_of_an_unreachable_node_are_not_acted_on():
    frame = node_frame("node_updated", 12, False, {"1/69/0": True})        # cached "closed" is stale
    assert parse_frame(frame) == [NodeAvailability(12, False)]


def test_node_without_availability_flag_still_yields_its_values():
    frame = json.dumps({"event": "node_updated", "data": {"node_id": 12, "attributes": {"1/69/0": True}}})
    assert parse_frame(frame) == [SensorEvent(12, True, snapshot=True)]


def test_malformed_node_frames_are_ignored():
    for data in ({"available": False}, {"node_id": "x", "available": False}, {"node_id": 1, "attributes": 5}):
        assert parse_frame(json.dumps({"event": "node_updated", "data": data})) == []
    assert parse_frame(json.dumps({"event": "node_removed", "data": 12})) == []


def test_snapshot_includes_availability_and_skips_offline_nodes_values():
    result = [
        {"node_id": 12, "available": True, "attributes": {"1/69/0": True}},
        {"node_id": 13, "available": False, "attributes": {"1/69/0": False}},
    ]
    assert events_from_snapshot(result) == [
        NodeAvailability(12, True), SensorEvent(12, True, snapshot=True), NodeAvailability(13, False),
    ]


# ---------------------------------------------------------------- remote buttons (Switch cluster) and lights

from matter_watchdog.protocol import (  # noqa: E402
    INITIAL_PRESS,
    LONG_PRESS,
    MULTI_PRESS_COMPLETE,
    MULTI_PRESS_ONGOING,
    SwitchEvent,
)


def node_event(node, endpoint, event_id, number=None, data=None, cluster=59):
    payload = {"node_id": node, "endpoint_id": endpoint, "cluster_id": cluster, "event_id": event_id,
               "data": data or {}}
    if number is not None:
        payload["event_number"] = number
    return json.dumps({"event": "node_event", "data": payload})


def test_switch_events_with_press_counts():
    assert parse_frame(node_event(30, 3, INITIAL_PRESS, 10, {"newPosition": 1})) == [
        SwitchEvent(30, 3, INITIAL_PRESS, None, 10)]
    assert parse_frame(node_event(30, 1, MULTI_PRESS_ONGOING, 11, {"currentNumberOfPressesCounted": 4})) == [
        SwitchEvent(30, 1, MULTI_PRESS_ONGOING, 4, 11)]
    assert parse_frame(node_event(30, 3, MULTI_PRESS_COMPLETE, 12,
                                  {"previousPosition": 0, "totalNumberOfPressesCounted": 2})) == [
        SwitchEvent(30, 3, MULTI_PRESS_COMPLETE, 2, 12)]
    assert parse_frame(node_event(30, 3, LONG_PRESS)) == [SwitchEvent(30, 3, LONG_PRESS, None, None)]


def test_other_node_events_and_malformed_ones_are_ignored():
    assert parse_frame(node_event(30, 3, 1, cluster=6)) == []                       # not the Switch cluster
    for payload in ({"node_id": 30, "cluster_id": 59}, {"node_id": "x", "endpoint_id": 1, "cluster_id": 59,
                                                        "event_id": 1}, "junk"):
        assert parse_frame(json.dumps({"event": "node_event", "data": payload})) == []


def test_light_attributes_are_surfaced_for_all_three_light_clusters():
    assert parse_frame(frame(40, "1/6/0", True)) == [AttributeUpdate(40, 1, 6, 0, True)]
    assert parse_frame(frame(40, "1/8/0", 128)) == [AttributeUpdate(40, 1, 8, 0, 128)]
    assert parse_frame(frame(40, "1/768/7", 370)) == [AttributeUpdate(40, 1, 768, 7, 370)]


def test_plug_measurement_attributes_are_surfaced():
    assert parse_frame(frame(50, "1/144/8", 61500)) == [AttributeUpdate(50, 1, 144, 8, 61500)]      # active power
    energy = {"energy": 12_345_678, "startTimestamp": 1, "endTimestamp": 2}
    assert parse_frame(frame(50, "1/145/1", energy)) == [AttributeUpdate(50, 1, 145, 1, energy)]   # cumulative energy


def test_snapshot_of_a_plug_node_yields_its_measurements():
    node = {"node_id": 50, "available": True, "attributes": {
        "1/6/0": True, "1/144/8": 1000, "1/145/1": {"energy": 5}, "1/29/0": [{"deviceType": 266}]}}
    events = events_from_snapshot([node])
    assert AttributeUpdate(50, 1, 144, 8, 1000) in events and AttributeUpdate(50, 1, 145, 1, {"energy": 5}) in events
    assert not [e for e in events if isinstance(e, SensorEvent)]
