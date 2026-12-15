import asyncio

from matter_watchdog.client import NotConnectedError
from matter_watchdog.config import Config, ThermostatConfig
from matter_watchdog.protocol import AttributeUpdate, SensorEvent
from matter_watchdog.thermostat import ThermostatService, ThermostatTracker
from matter_watchdog.window_control import WindowController

OPEN = lambda i, snapshot=False: SensorEvent(i, False, snapshot)
CLOSE = lambda i: SensorEvent(i, True)


class FakeSender:
    def __init__(self, fail_first=0):
        self.calls = []
        self.fail_first = fail_first

    async def request(self, command, args=None):
        if self.fail_first > 0:
            self.fail_first -= 1
            raise NotConnectedError("down")
        self.calls.append((command, args))
        return []

    def values(self, node_id):
        return [a["value"] for _, a in self.calls if a["node_id"] == node_id]


def build(*thermostats, sender=None):
    config = Config("ws://x", None, 2.0, {}, {t.node_id: t for t in thermostats}, None, 60.0)
    sender = sender or FakeSender()
    tracker = ThermostatTracker(config)
    return WindowController(config, ThermostatService(config, sender, tracker)), sender, tracker


def th(node_id=21, sensors=(12,), delay=0.05, repeat=0.05, **kw):
    return ThermostatConfig(
        node_id, f"t{node_id}", window_sensors=sensors,
        window_open_delay=delay, window_repeat_interval=repeat, **kw,
    )


def test_lowers_after_delay_repeats_and_stops_on_close():
    async def scenario():
        wc, sender, _ = build(th(min_setpoint=7))
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.03)
        before_delay = len(sender.calls)
        await asyncio.sleep(0.25)
        during = len(sender.calls)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.02)
        at_close = len(sender.calls)
        await asyncio.sleep(0.2)
        await wc.aclose()
        return before_delay, during, at_close, len(sender.calls), sender.values(21)

    before_delay, during, at_close, after, values = asyncio.run(scenario())
    assert before_delay == 0                 # nothing during the delay
    assert during >= 3                       # repeated while open
    assert after == at_close                 # nothing after closing
    assert set(values) == {700}              # always the minimum (7.0 degC)


def test_closing_within_delay_sends_nothing():
    async def scenario():
        wc, sender, _ = build(th(delay=0.1))
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.03)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.2)
        await wc.aclose()
        return sender.calls
    assert asyncio.run(scenario()) == []


def test_multiple_sensors_window_open_until_all_closed():
    async def scenario():
        wc, sender, _ = build(th(sensors=(12, 13)))
        wc.handle_event(OPEN(12))
        wc.handle_event(OPEN(13))
        await asyncio.sleep(0.12)
        wc.handle_event(CLOSE(12))          # 13 still open -> keep going
        n1 = len(sender.calls)
        await asyncio.sleep(0.15)
        n2 = len(sender.calls)
        wc.handle_event(CLOSE(13))          # now everything is closed
        await asyncio.sleep(0.02)
        n3 = len(sender.calls)
        await asyncio.sleep(0.15)
        n4 = len(sender.calls)
        await wc.aclose()
        return n1, n2, n3, n4
    n1, n2, n3, n4 = asyncio.run(scenario())
    assert n2 > n1 and n4 == n3


def test_second_sensor_opening_does_not_restart_the_delay():
    async def scenario():
        wc, sender, _ = build(th(sensors=(12, 13), delay=0.1))
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.06)
        wc.handle_event(OPEN(13))           # must not postpone the first send
        await asyncio.sleep(0.07)           # t=0.13 > 0.1
        n = len(sender.calls)
        await wc.aclose()
        return n
    assert asyncio.run(scenario()) >= 1


def test_shared_sensor_controls_several_thermostats_and_unrelated_ignored():
    async def scenario():
        wc, sender, _ = build(th(21, (12,)), th(22, (12,)), th(23, (99,)))
        wc.handle_event(OPEN(12))
        wc.handle_event(OPEN(555))          # unrelated sensor
        await asyncio.sleep(0.12)
        await wc.aclose()
        return sender
    sender = asyncio.run(scenario())
    assert sender.values(21) and sender.values(22) and not sender.values(23)


def test_failed_sends_are_retried():
    async def scenario():
        wc, sender, _ = build(th(), sender=FakeSender(fail_first=2))
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.3)
        await wc.aclose()
        return sender.calls
    assert len(asyncio.run(scenario())) >= 1   # survived two failures, kept trying


def test_uses_stricter_of_configured_and_device_minimum():
    async def scenario():
        wc, sender, tracker = build(th(min_setpoint=5))
        tracker.handle_event(AttributeUpdate(21, 1, 513, 0x15, 1200))  # device min 12 degC
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.1)
        await wc.aclose()
        return sender.values(21)
    assert set(asyncio.run(scenario())) == {1200}


def test_snapshot_open_window_is_handled_and_snapshot_close_stops_it():
    async def scenario():
        wc, sender, _ = build(th())
        wc.handle_event(OPEN(12, snapshot=True))      # window already open at (re)connect
        await asyncio.sleep(0.12)
        n = len(sender.calls)
        wc.handle_event(SensorEvent(12, True, snapshot=True))   # closed while offline
        await asyncio.sleep(0.02)
        m = len(sender.calls)
        await asyncio.sleep(0.15)
        k = len(sender.calls)
        await wc.aclose()
        return n, m, k
    n, m, k = asyncio.run(scenario())
    assert n >= 1 and k == m


def test_disabled_without_window_sensors():
    wc, _, _ = build(ThermostatConfig(21, "t"))
    assert not wc.enabled


def test_default_window_minimum_is_5_5_degrees():
    async def scenario():
        wc, sender, _ = build(th())                 # no explicit min_setpoint -> 5.5 default
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.1)
        await wc.aclose()
        return sender.values(21)
    assert set(asyncio.run(scenario())) == {550}


# ---------------------------------------------------------------- restore after close

from matter_watchdog.state_store import SetpointMemory  # noqa: E402


class ScriptedSender(FakeSender):
    """FakeSender whose next N requests can be made to fail."""

    def __init__(self):
        super().__init__()
        self.fail_next = 0

    async def request(self, command, args=None):
        if self.fail_next > 0:
            self.fail_next -= 1
            raise NotConnectedError("down")
        return await super().request(command, args)


def build_restore(*thermostats, previous=2100, memory=None, grace=0.02):
    config = Config("ws://x", None, 2.0, {}, {t.node_id: t for t in thermostats}, None, 60.0)
    sender = ScriptedSender()
    tracker = ThermostatTracker(config)
    if previous is not None:
        tracker.handle_event(AttributeUpdate(21, 1, 513, 0x12, previous))
    memory = memory if memory is not None else SetpointMemory()
    wc = WindowController(config, ThermostatService(config, sender, tracker), memory, startup_grace=grace)
    return wc, sender, tracker, memory


def test_previous_setpoint_is_restored_once_after_all_windows_close():
    async def scenario():
        wc, sender, tracker, memory = build_restore(th(sensors=(12, 13)))
        wc.handle_event(OPEN(12))
        wc.handle_event(OPEN(13))
        await asyncio.sleep(0.12)
        # device reports the lowered value; this must not overwrite what we remembered
        tracker.handle_event(AttributeUpdate(21, 1, 513, 0x12, 550))
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.1)
        still_low = sender.values(21)[-1]          # 13 is still open -> still lowering
        wc.handle_event(CLOSE(13))
        await asyncio.sleep(0.1)
        calls = list(sender.values(21))
        await asyncio.sleep(0.15)
        await wc.aclose()
        return still_low, calls, sender.values(21), memory.get(21)

    still_low, calls, final, remembered = asyncio.run(scenario())
    assert still_low == 550
    assert calls[-1] == 2100 and calls.count(2100) == 1    # restored exactly once ...
    assert final == calls                                  # ... and nothing is sent afterwards
    assert remembered is None                              # memory cleared after success


def test_no_restore_when_window_closes_before_the_delay():
    async def scenario():
        wc, sender, _, memory = build_restore(th(delay=0.1))
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.03)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.2)
        await wc.aclose()
        return sender.calls, memory.get(21)
    assert asyncio.run(scenario()) == ([], None)


def test_restore_is_retried_until_it_succeeds():
    async def scenario():
        wc, sender, _, memory = build_restore(th())
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.1)
        sender.fail_next = 2
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.35)
        await wc.aclose()
        return sender.values(21), memory.get(21)
    values, remembered = asyncio.run(scenario())
    assert values[-1] == 2100 and remembered is None


def test_reopening_during_restore_keeps_the_original_previous_setpoint():
    async def scenario():
        wc, sender, _, memory = build_restore(th())
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.1)
        sender.fail_next = 100                     # restore keeps failing ...
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.08)
        wc.handle_event(OPEN(12))                  # ... and the window opens again
        sender.fail_next = 0
        await asyncio.sleep(0.15)
        remembered = memory.get(21)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.1)
        await wc.aclose()
        return remembered, sender.values(21)
    remembered, values = asyncio.run(scenario())
    assert remembered == 21.0 and values[-1] == 2100


def test_unknown_previous_setpoint_means_nothing_to_restore():
    async def scenario():
        wc, sender, _, memory = build_restore(th(), previous=None)
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.1)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.1)
        await wc.aclose()
        return set(sender.values(21)), memory.get(21)
    assert asyncio.run(scenario()) == ({550}, None)


def test_hopeless_restore_is_dropped_instead_of_retried_forever():
    async def scenario():
        wc, sender, _, memory = build_restore(th(max_setpoint=25), previous=3500)   # 35 > 25
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.1)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.2)
        await wc.aclose()
        return set(sender.values(21)), memory.get(21)
    assert asyncio.run(scenario()) == ({550}, None)


def test_pending_restore_survives_a_restart(tmp_path):
    path = tmp_path / "state.json"
    SetpointMemory(path).set(21, 21.5)             # saved by the previous run

    async def scenario():
        wc, sender, _, memory = build_restore(th(), previous=550, memory=SetpointMemory(path))
        wc.handle_event(SensorEvent(12, True, snapshot=True))   # window found closed after restart
        await asyncio.sleep(0.15)
        await wc.aclose()
        return sender.values(21), memory.get(21)
    values, remembered = asyncio.run(scenario())
    assert values == [2150] and remembered is None
    assert SetpointMemory(path).get(21) is None


def test_restart_while_window_open_keeps_the_saved_setpoint():
    async def scenario():
        mem = SetpointMemory()
        mem.set(21, 21.5)                          # saved before the restart; valve is at the minimum now
        wc, sender, _, memory = build_restore(th(sensors=(12, 13)), previous=550, memory=mem)
        # resync order: 12 reports closed, then 13 reports open
        wc.handle_event(SensorEvent(12, True, snapshot=True))
        wc.handle_event(SensorEvent(13, False, snapshot=True))
        await asyncio.sleep(0.2)                   # longer than the startup grace and the delay
        still_open = (set(sender.values(21)), memory.get(21))
        wc.handle_event(CLOSE(13))
        await asyncio.sleep(0.1)
        await wc.aclose()
        return still_open, sender.values(21)[-1]
    (values, remembered), last = asyncio.run(scenario())
    assert values == {550} and remembered == 21.5    # no premature restore, original value kept
    assert last == 2150                              # restored once everything is closed


# ---------------------------------------------------------------- restore switched off

def test_restore_disabled_keeps_lowering_but_never_restores():
    async def scenario():
        wc, sender, _, memory = build_restore(th(window_restore=False))
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.15)
        lowered = len(sender.calls)
        remembered_while_open = memory.get(21)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.2)
        await wc.aclose()
        return lowered, set(sender.values(21)), len(sender.calls), remembered_while_open
    lowered, values, total, remembered = asyncio.run(scenario())
    assert lowered >= 2                 # lowering still works
    assert values == {550}              # only minimum values, never the previous setpoint
    assert total == lowered             # and nothing at all after the window closed
    assert remembered is None           # nothing saved either


def test_disabling_restore_drops_a_setpoint_saved_by_an_earlier_run(tmp_path):
    path = tmp_path / "state.json"
    SetpointMemory(path).set(21, 21.5)

    async def scenario():
        wc, sender, _, memory = build_restore(
            th(window_restore=False), previous=550, memory=SetpointMemory(path)
        )
        wc.handle_event(SensorEvent(12, True, snapshot=True))   # closed after restart
        await asyncio.sleep(0.15)
        await wc.aclose()
        return sender.calls, memory.get(21)
    calls, remembered = asyncio.run(scenario())
    assert calls == [] and remembered is None
    assert SetpointMemory(path).get(21) is None


def test_restore_can_differ_per_thermostat():
    async def scenario():
        config = Config("ws://x", None, 2.0, {},
                        {21: th(21, (12,), window_restore=True), 22: th(22, (12,), window_restore=False)},
                        None, 60.0)
        sender = ScriptedSender()
        tracker = ThermostatTracker(config)
        for node in (21, 22):
            tracker.handle_event(AttributeUpdate(node, 1, 513, 0x12, 2100))
        wc = WindowController(config, ThermostatService(config, sender, tracker), SetpointMemory())
        wc.handle_event(OPEN(12))
        await asyncio.sleep(0.12)
        wc.handle_event(CLOSE(12))
        await asyncio.sleep(0.12)
        await wc.aclose()
        return sender.values(21), sender.values(22)
    restored, not_restored = asyncio.run(scenario())
    assert restored[-1] == 2100
    assert set(not_restored) == {550}
