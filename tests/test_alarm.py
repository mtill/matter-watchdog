import asyncio
from datetime import datetime

from matter_watchdog.alarm import AlarmManager
from matter_watchdog.config import BuzzerConfig, Config, NodeConfig
from matter_watchdog.notifier import NotificationError
from matter_watchdog.protocol import SensorEvent
from matter_watchdog.quiet_hours import QuietHours


class FakeNotifier:
    def __init__(self, fail=False):
        self.sent: list[str] = []
        self.fail = fail

    async def send(self, payload):
        self.sent.append(payload)
        if self.fail:
            raise NotificationError("boom")


def make_config(*nodes, cancel_window=5.0):
    return Config("ws://x", BuzzerConfig("h", 1), cancel_window, {n.node_id: n for n in nodes})


def node(i, timeout=0.05, sends=1, repeat=0.01, quiet=None):
    return NodeConfig(i, f"n{i}", f"P{i}", timeout, sends, repeat, quiet)


OPEN = lambda i: SensorEvent(i, False)
CLOSE = lambda i: SensorEvent(i, True)


def test_alert_fires_after_timeout():
    async def scenario():
        n = FakeNotifier()
        m = AlarmManager(make_config(node(1)), n)
        m.handle_event(OPEN(1))
        await asyncio.sleep(0.15)
        await m.aclose()
        return n.sent
    assert asyncio.run(scenario()) == ["P1"]


def test_close_before_timeout_cancels():
    async def scenario():
        n = FakeNotifier()
        m = AlarmManager(make_config(node(1, timeout=0.1), cancel_window=0), n)
        m.handle_event(OPEN(1))
        await asyncio.sleep(0.02)
        m.handle_event(CLOSE(1))
        await asyncio.sleep(0.2)
        await m.aclose()
        return n.sent
    assert asyncio.run(scenario()) == []


def test_repeats_and_survives_failures():
    async def scenario():
        n = FakeNotifier(fail=True)
        m = AlarmManager(make_config(node(1, sends=3)), n)
        m.handle_event(OPEN(1))
        await asyncio.sleep(0.3)
        await m.aclose()
        return n.sent
    assert asyncio.run(scenario()) == ["P1"] * 3


def test_quick_open_close_cancels_all_alarms():
    async def scenario():
        n = FakeNotifier()
        m = AlarmManager(make_config(node(1, 0.1), node(2, 0.1)), n)
        m.handle_event(OPEN(2))
        m.handle_event(OPEN(1))
        m.handle_event(CLOSE(1))  # gesture on node 1 silences node 2
        await asyncio.sleep(0.25)
        await m.aclose()
        return n.sent
    assert asyncio.run(scenario()) == []


def test_slow_close_is_not_a_gesture():
    async def scenario():
        n = FakeNotifier()
        m = AlarmManager(make_config(node(1, 0.2), node(2, 0.1), cancel_window=0.01), n)
        m.handle_event(OPEN(2))
        m.handle_event(OPEN(1))
        await asyncio.sleep(0.03)
        m.handle_event(CLOSE(1))
        await asyncio.sleep(0.2)
        await m.aclose()
        return n.sent
    assert asyncio.run(scenario()) == ["P2"]


def test_quiet_hours_suppress_alarm():
    async def scenario():
        n = FakeNotifier()
        quiet = QuietHours.parse(["00:00", "23:59"])
        m = AlarmManager(make_config(node(1, quiet=quiet)), n, now=lambda: datetime(2026, 1, 1, 12, 0))
        m.handle_event(OPEN(1))
        await asyncio.sleep(0.15)
        await m.aclose()  # must cancel the long quiet-hours sleep cleanly
        return n.sent
    assert asyncio.run(scenario()) == []


def test_unknown_node_ignored():
    async def scenario():
        m = AlarmManager(make_config(node(1)), FakeNotifier())
        m.handle_event(OPEN(99))
        await m.aclose()
    asyncio.run(scenario())


def test_quiet_hours_are_rechecked_so_a_clock_jump_cannot_delay_the_alarm():
    """Regression: one long sleep until the window's end ignored DST / clock changes."""
    async def scenario():
        n = FakeNotifier()
        quiet = QuietHours.parse(["10:00", "14:00"])
        wall = {"now": datetime(2026, 1, 1, 12, 0)}          # inside quiet hours: 2 h to go
        m = AlarmManager(make_config(node(1, quiet=quiet)), n, now=lambda: wall["now"],
                         quiet_poll_interval=0.02)
        m.handle_event(OPEN(1))
        await asyncio.sleep(0.15)
        before = list(n.sent)
        wall["now"] = datetime(2026, 1, 1, 15, 0)            # the clock jumps past the window
        await asyncio.sleep(0.15)
        await m.aclose()
        return before, n.sent
    before, after = asyncio.run(scenario())
    assert before == [] and after == ["P1"]


def test_quiet_hours_announced_only_once(caplog):
    async def scenario():
        quiet = QuietHours.parse(["10:00", "14:00"])
        m = AlarmManager(make_config(node(1, quiet=quiet)), FakeNotifier(),
                         now=lambda: datetime(2026, 1, 1, 12, 0), quiet_poll_interval=0.01)
        m.handle_event(OPEN(1))
        await asyncio.sleep(0.2)                              # many poll cycles
        await m.aclose()
    with caplog.at_level("INFO"):
        asyncio.run(scenario())
    assert caplog.text.count("paused until its quiet hours end") == 1
