import asyncio

import pytest

from matter_watchdog.config import Config, ThermostatConfig
from matter_watchdog.protocol import AttributeUpdate
from matter_watchdog.thermostat import ThermostatError, ThermostatService, ThermostatTracker


class ListHistory:
    def __init__(self):
        self.entries = []

    def record(self, entry):
        self.entries.append(entry)


class FakeSender:
    def __init__(self):
        self.calls = []

    async def request(self, command, args=None):
        self.calls.append((command, args))
        return []


def make_config(**kw):
    return Config("ws://x", None, 2.0, {}, {21: ThermostatConfig(21, "Living", **kw)}, None, 60.0)


def upd(attr, value, node=21, endpoint=1, cluster=513):
    return AttributeUpdate(node, endpoint, cluster, attr, value)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_state_is_built_from_updates():
    t = ThermostatTracker(make_config())
    for u in (upd(0, 2150), upd(0x12, 2000), upd(0x1C, 4), upd(8, 35)):
        t.handle_event(u)
    s = t.state(21)
    assert (s.temperature, s.heating_setpoint, s.mode_name, s.heating_demand) == (21.5, 20.0, "heat", 35)


def test_irrelevant_updates_are_ignored():
    t = ThermostatTracker(make_config())
    t.handle_event(upd(0, 2000, node=99))
    t.handle_event(upd(0, 2000, endpoint=2))
    t.handle_event(upd(0, 2000, cluster=6))
    t.handle_event(upd(0, "garbage"))
    t.handle_event(upd(0, True))
    assert t.state(21) is None and t.state(99) is None


def test_history_records_changes_only_and_throttles_temperature():
    hist, clock = ListHistory(), Clock()
    t = ThermostatTracker(make_config(), hist, clock=clock)
    t.handle_event(upd(0x12, 2000))
    t.handle_event(upd(0x12, 2000))      # unchanged -> nothing
    t.handle_event(upd(0x12, 2100))      # setpoint change always recorded
    t.handle_event(upd(0, 2100))         # first temperature recorded
    clock.t = 10
    t.handle_event(upd(0, 2110))         # throttled (< 60s)
    clock.t = 70
    t.handle_event(upd(0, 2120))         # recorded
    t.handle_event(upd(0x15, 500))       # limits are state only, not history
    assert [(e.metric, e.value) for e in hist.entries] == [
        ("heating_setpoint", 20.0), ("heating_setpoint", 21.0),
        ("temperature", 21.0), ("temperature", 21.2),
    ]
    assert t.state(21).temperature == 21.2  # state itself is never throttled


def test_set_setpoint_writes_centidegrees():
    sender = FakeSender()
    cfg = make_config()
    svc = ThermostatService(cfg, sender, ThermostatTracker(cfg))
    asyncio.run(svc.set_heating_setpoint(21, 21.5))
    assert sender.calls == [
        ("write_attribute", {"node_id": 21, "attribute_path": "1/513/18", "value": 2150})
    ]


def test_set_setpoint_uses_configured_endpoint():
    sender = FakeSender()
    cfg = make_config(endpoint=2)
    asyncio.run(ThermostatService(cfg, sender, ThermostatTracker(cfg)).set_heating_setpoint(21, 20))
    assert sender.calls[0][1]["attribute_path"] == "2/513/18"


def test_set_setpoint_validation():
    sender = FakeSender()
    cfg = make_config(min_setpoint=10, max_setpoint=25)
    tracker = ThermostatTracker(cfg)
    svc = ThermostatService(cfg, sender, tracker)

    for bad, node in [(35, 21), (5, 21), (float("nan"), 21), (20, 99)]:
        with pytest.raises(ThermostatError):
            asyncio.run(svc.set_heating_setpoint(node, bad))

    tracker.handle_event(upd(0x16, 2200))  # device reports a stricter max of 22 C
    assert svc.allowed_range(21) == (10, 22)
    with pytest.raises(ThermostatError):
        asyncio.run(svc.set_heating_setpoint(21, 23))
    assert sender.calls == []  # nothing was sent for rejected values


def _service(**kw):
    sender = FakeSender()
    cfg = make_config(**kw)
    tracker = ThermostatTracker(cfg)
    return ThermostatService(cfg, sender, tracker), sender, tracker


def test_setpoint_is_rounded_to_half_degrees():
    svc, sender, _ = _service()
    sent = [asyncio.run(svc.set_heating_setpoint(21, v)) for v in (20.3, 20.25, 20.74, 20.75, 21.0)]
    assert sent == [20.5, 20.5, 20.5, 21.0, 21.0]
    assert [c[1]["value"] for c in sender.calls] == [2050, 2050, 2050, 2100, 2100]


def test_default_minimum_is_5_5_and_lower_values_are_rejected():
    svc, sender, _ = _service()
    assert svc.allowed_range(21) == (5.5, 30.0)
    assert asyncio.run(svc.set_heating_setpoint(21, 5.5)) == 5.5
    assert sender.calls[-1][1]["value"] == 550
    for bad in (5.4, 5.0):
        with pytest.raises(ThermostatError):
            asyncio.run(svc.set_heating_setpoint(21, bad))


def test_range_is_rounded_inwards_to_the_step_grid():
    svc, _, tracker = _service(min_setpoint=5.2, max_setpoint=29.9)
    assert svc.allowed_range(21) == (5.5, 29.5)
    tracker.handle_event(upd(0x15, 625))            # device min 6.25 -> next valid step is 6.5
    assert svc.allowed_range(21)[0] == 6.5


def test_custom_step():
    svc, sender, _ = _service(setpoint_step=1.0, min_setpoint=6)
    assert asyncio.run(svc.set_heating_setpoint(21, 20.4)) == 20.0
    assert svc.allowed_range(21) == (6.0, 30.0)


# ---------------------------------------------------------------- trailing temperature value

def make_trailing(interval=0.1):
    hist = ListHistory()
    cfg = Config("ws://x", None, 2.0, {}, {21: ThermostatConfig(21, "Living")}, None, interval)
    return ThermostatTracker(cfg, hist), hist


def temps(hist):
    return [e.value for e in hist.entries if e.metric == "temperature"]


def test_throttled_temperature_is_written_when_the_interval_ends():
    async def scenario():
        t, hist = make_trailing()
        for raw in (2100, 2120, 2140):          # one reading, then two inside the interval
            t.handle_event(upd(0, raw))
        immediately = temps(hist)
        await asyncio.sleep(0.25)
        return immediately, temps(hist)
    immediately, later = asyncio.run(scenario())
    assert immediately == [21.0]
    assert later == [21.0, 21.4]                # the newest value is kept, the in-between one is not


def test_value_that_drifted_and_returned_is_not_duplicated():
    async def scenario():
        t, hist = make_trailing()
        for raw in (2100, 2120, 2100):
            t.handle_event(upd(0, raw))
        await asyncio.sleep(0.25)
        return temps(hist)
    assert asyncio.run(scenario()) == [21.0]


def test_flush_on_shutdown_writes_the_held_back_value_exactly_once():
    async def scenario():
        t, hist = make_trailing(interval=10)    # the timer would not fire for a long time
        t.handle_event(upd(0, 2100))
        t.handle_event(upd(0, 2150))
        t.flush()
        t.flush()                               # idempotent
        await asyncio.sleep(0.05)
        return temps(hist)
    assert asyncio.run(scenario()) == [21.0, 21.5]


def test_a_later_regular_reading_supersedes_the_held_back_one():
    async def scenario():
        t, hist = make_trailing(interval=0.1)
        t.handle_event(upd(0, 2100))
        t.handle_event(upd(0, 2110))            # held back
        await asyncio.sleep(0.15)               # timer fires -> 21.1 written
        t.handle_event(upd(0, 2130))            # interval over -> recorded normally
        await asyncio.sleep(0.2)
        return temps(hist)
    assert asyncio.run(scenario()) == [21.0, 21.1, 21.3]    # in order, no stale duplicate afterwards


# ---------------------------------------------------------------- heating demand is throttled like temperature

def test_chatty_heating_demand_does_not_flood_the_history():
    hist, clock = ListHistory(), Clock()
    cfg = Config("ws://x", None, 2.0, {}, {21: ThermostatConfig(21, "Living")}, None, 60.0)
    t = ThermostatTracker(cfg, hist, clock=clock)
    for i in range(300):                         # a valve reporting its demand every few seconds
        clock.t = i * 3
        t.handle_event(upd(0x08, i % 100))
    metrics = [e.metric for e in hist.entries]
    assert set(metrics) == {"heating_demand"}
    assert len(metrics) <= 300 * 3 / 60 + 1      # about one row per minute, not one per change
    assert t.state(21).heating_demand == 299 % 100     # the live state is never throttled


def test_setpoint_and_mode_changes_are_never_throttled():
    hist = ListHistory()
    cfg = Config("ws://x", None, 2.0, {}, {21: ThermostatConfig(21, "Living")}, None, 3600.0)
    t = ThermostatTracker(cfg, hist, clock=Clock())
    for raw in (2000, 2050, 2100, 2150):
        t.handle_event(upd(0x12, raw))
    for mode in (4, 0, 4):
        t.handle_event(upd(0x1C, mode))
    assert [e.metric for e in hist.entries].count("heating_setpoint") == 4
    assert [e.metric for e in hist.entries].count("system_mode") == 3


def test_trailing_heating_demand_is_written_when_the_interval_ends():
    async def scenario():
        hist = ListHistory()
        cfg = Config("ws://x", None, 2.0, {}, {21: ThermostatConfig(21, "Living")}, None, 0.1)
        t = ThermostatTracker(cfg, hist)
        for pct in (10, 20, 30):
            t.handle_event(upd(0x08, pct))
        await asyncio.sleep(0.25)
        return [e.value for e in hist.entries]
    assert asyncio.run(scenario()) == [10, 30]
