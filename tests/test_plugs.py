import asyncio

import pytest

from matter_watchdog.config import parse_config
from matter_watchdog.plugs import PlugError, PlugService, PlugTracker
from matter_watchdog.protocol import AttributeUpdate

ON_OFF, POWER, ENERGY = 0x0006, 0x0090, 0x0091


class ListHistory:
    def __init__(self):
        self.entries = []

    def record(self, entry):
        self.entries.append(entry)

    def metrics(self, name):
        return [e.value for e in self.entries if e.metric == name]


class FakeSender:
    def __init__(self):
        self.calls = []

    async def request(self, command, args=None):
        self.calls.append((command, args))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def config(**plug):
    return parse_config({"websocket_url": "ws://x", "plugs": {"50": {"name": "Garden", **plug}, "51": {}}})


def update(tracker, node, cluster, attribute, value, endpoint=1):
    tracker.handle_event(AttributeUpdate(node, endpoint, cluster, attribute, value))


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- state and units

def test_measurements_are_converted_to_w_v_a_kwh():
    tracker = PlugTracker(config())
    update(tracker, 50, ON_OFF, 0, True)
    update(tracker, 50, POWER, 8, 61_500)                   # mW
    update(tracker, 50, POWER, 4, 231_400)                  # mV
    update(tracker, 50, POWER, 5, 266)                      # mA
    update(tracker, 50, ENERGY, 1, {"energy": 12_345_678, "startTimestamp": 1})     # mWh
    s = tracker.state(50)
    assert (s.on, s.power_w, s.voltage_v, s.current_a, s.energy_kwh) == (True, 61.5, 231.4, 0.266, 12.345678)


def test_energy_struct_is_accepted_keyed_by_field_name_or_by_tag():
    tracker = PlugTracker(config())
    update(tracker, 50, ENERGY, 1, {"0": 2_000_000})
    assert tracker.state(50).energy_kwh == 2.0
    update(tracker, 50, ENERGY, 1, {"energy": 3_500_000})
    assert tracker.state(50).energy_kwh == 3.5


def test_unknown_values_and_unusable_data_do_not_disturb_the_state():
    tracker = PlugTracker(config())
    update(tracker, 50, POWER, 8, 10_000)
    update(tracker, 50, POWER, 8, None)                     # "unknown right now" is a valid report
    assert tracker.state(50).power_w is None
    update(tracker, 50, POWER, 8, "garbage")
    update(tracker, 50, POWER, 8, True)                     # a bool is not a number
    update(tracker, 50, ENERGY, 1, 5)                       # not a struct
    update(tracker, 50, ENERGY, 1, {"unrelated": 1})
    update(tracker, 50, ON_OFF, 0, 1)                       # not a boolean
    s = tracker.state(50)
    assert (s.power_w, s.energy_kwh, s.on) == (None, None, None)


def test_other_nodes_endpoints_and_attributes_are_ignored():
    tracker = PlugTracker(config())
    update(tracker, 99, ON_OFF, 0, True)                    # not a configured plug
    update(tracker, 50, ON_OFF, 0, True, endpoint=2)        # another outlet
    update(tracker, 50, POWER, 14, 50_000)                  # frequency: not tracked
    update(tracker, 50, 0x0201, 0, 2000)                    # a thermostat attribute
    assert tracker.state(99) is None and tracker.state(50) is None


def test_endpoint_is_configurable():
    tracker = PlugTracker(config(endpoint=2))
    update(tracker, 50, ON_OFF, 0, True, endpoint=1)
    update(tracker, 50, ON_OFF, 0, True, endpoint=2)
    assert tracker.state(50).on is True


# ---------------------------------------------------------------- history

def test_on_off_changes_are_always_recorded_and_measurements_are_throttled():
    hist, clock = ListHistory(), Clock()
    tracker = PlugTracker(config(), hist, clock=clock)
    update(tracker, 50, ON_OFF, 0, False)
    update(tracker, 50, ON_OFF, 0, True)
    update(tracker, 50, ON_OFF, 0, True)                    # unchanged: nothing
    update(tracker, 50, ON_OFF, 0, False)
    assert hist.metrics("on") == [0, 1, 0]                  # integers, every change, never throttled

    for i in range(100):                                    # a load whose power flickers every 3 s
        clock.t = i * 3
        update(tracker, 50, POWER, 8, 50_000 + i * 100)
    assert 4 <= len(hist.metrics("power_w")) <= 6           # about one row per minute (300 s), not one per change
    assert tracker.state(50).power_w == 59.9                # the live state is never throttled


def test_voltage_current_and_energy_are_recorded_under_their_own_metric():
    hist = ListHistory()
    tracker = PlugTracker(config(), hist, clock=Clock())
    update(tracker, 50, POWER, 4, 230_000)
    update(tracker, 50, POWER, 5, 1_000)
    update(tracker, 50, ENERGY, 1, {"energy": 1_500_000})
    assert (hist.metrics("voltage_v"), hist.metrics("current_a"), hist.metrics("energy_kwh")) == ([230.0], [1.0], [1.5])
    assert {e.name for e in hist.entries} == {"Garden"} and {e.node_id for e in hist.entries} == {50}


def test_the_last_reading_is_written_when_the_throttle_interval_ends():
    async def scenario():
        hist = ListHistory()
        cfg = parse_config({"websocket_url": "ws://x", "plugs": {"50": {}}, "plug_history_min_interval_seconds": 0.1})
        tracker = PlugTracker(cfg, hist)
        for watts in (10_000, 20_000, 30_000):
            update(tracker, 50, POWER, 8, watts)
        await asyncio.sleep(0.25)
        return hist.metrics("power_w")
    assert run(scenario()) == [10.0, 30.0]


def test_flush_on_shutdown_writes_the_held_back_reading():
    async def scenario():
        hist = ListHistory()
        cfg = parse_config({"websocket_url": "ws://x", "plugs": {"50": {}}, "plug_history_min_interval_seconds": 60})
        tracker = PlugTracker(cfg, hist)
        update(tracker, 50, POWER, 8, 10_000)
        update(tracker, 50, POWER, 8, 25_000)
        tracker.flush()
        return hist.metrics("power_w")
    assert run(scenario()) == [10.0, 25.0]


def test_without_a_history_store_nothing_is_recorded_and_flush_is_harmless():
    tracker = PlugTracker(config())
    update(tracker, 50, POWER, 8, 10_000)
    tracker.flush()
    assert tracker.state(50).power_w == 10.0


# ---------------------------------------------------------------- commands

def test_on_off_toggle_use_the_onoff_cluster_on_the_plugs_endpoint():
    cfg = config(endpoint=2)
    sender = FakeSender()
    service = PlugService(cfg, sender, PlugTracker(cfg))
    for operation in (service.on, service.off, service.toggle):
        run(operation(50))
    assert sender.calls[0] == ("device_command", {"node_id": 50, "endpoint_id": 2, "cluster_id": 6,
                                                  "command_name": "On", "payload": {}})
    assert [a["command_name"] for _, a in sender.calls] == ["On", "Off", "Toggle"]


def test_is_on_and_unknown_plugs():
    cfg = config()
    sender, tracker = FakeSender(), PlugTracker(cfg)
    service = PlugService(cfg, sender, tracker)
    assert service.is_on(50) is None
    update(tracker, 50, ON_OFF, 0, True)
    assert service.is_on(50) is True and service.is_on(99) is None
    with pytest.raises(PlugError, match="not a configured plug"):
        run(service.on(99))
    assert sender.calls == []
