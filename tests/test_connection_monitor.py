import asyncio
import json
import sys

import pytest
from websockets.asyncio.server import serve

from helpers import eventually
from matter_watchdog.app import run
from matter_watchdog.client import MatterClient
from matter_watchdog.config import ConnectionAlertConfig, parse_config
from matter_watchdog.connection_monitor import ConnectionMonitor
from matter_watchdog.notifier import NotificationError

from test_integration import MockServer, free_port

URL = "ws://matter:5580/ws"


class FakeNotifier:
    def __init__(self, fail=False, delay=0.0):
        self.sent = []
        self.fail = fail
        self.delay = delay

    async def send(self, payload):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.sent.append(payload)
        if self.fail:
            raise NotificationError("mail server unreachable")


def cfg(after=0.1, sends=2, repeat=0.05, message="LOST {minutes} {url}", restored="BACK {minutes}"):
    return ConnectionAlertConfig(after=after, message=message, max_sends=sends,
                                 repeat_interval=repeat, restored_message=restored)


def monitor(config, notifier, **kw):
    return ConnectionMonitor(config, notifier, URL, **kw)


def run_async(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ lost alert

def test_alert_after_outage_repeats_and_stops_on_reconnect():
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(sends=5, repeat=0.05), n)
        m.start()
        m.set_connected(True)
        m.set_connected(False)                 # link drops
        await asyncio.sleep(0.05)
        before = list(n.sent)                  # within `after`: silent
        await asyncio.sleep(0.17)              # alert + a couple of repeats
        during = [s for s in n.sent if s.startswith("LOST")]
        m.set_connected(True)                  # restored: repeats must stop
        await asyncio.sleep(0.25)
        lost_after = [s for s in n.sent if s.startswith("LOST")]
        await m.aclose()
        return before, during, lost_after, n.sent
    before, during, lost_after, everything = run_async(scenario())
    assert before == [] and 1 <= len(during) < 5
    assert lost_after == during                # no further "lost" mails once the link is back
    assert everything[-1].startswith("BACK")


def test_never_connected_at_startup_alerts():
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(sends=1), n)
        m.start()                              # server never comes up
        await asyncio.sleep(0.25)
        await m.aclose()
        return n.sent
    assert run_async(scenario()) == [f"LOST 0 {URL}"]


def test_repeated_down_reports_do_not_restart_the_countdown():
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(after=0.12, sends=1), n)
        m.start()
        for _ in range(8):                     # failed reconnect attempts keep reporting "down"
            await asyncio.sleep(0.02)
            m.set_connected(False)
        await asyncio.sleep(0.05)
        await m.aclose()
        return n.sent
    assert run_async(scenario()) == [f"LOST 0 {URL}"]


def test_send_failures_are_survived_and_retried(caplog):
    async def scenario():
        n = FakeNotifier(fail=True)
        m = monitor(cfg(after=0.05, sends=3, repeat=0.03), n)
        m.start()
        await asyncio.sleep(0.3)
        await m.aclose()
        return n.sent
    with caplog.at_level("ERROR"):
        assert len(run_async(scenario())) == 3
    assert "NOT being watched" in caplog.text and "mail server unreachable" in caplog.text


def test_ignores_events_after_close():
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(after=0.05), n)
        await m.aclose()
        m.set_connected(False)
        await asyncio.sleep(0.15)
        return n.sent
    assert run_async(scenario()) == []


def test_messages_report_the_real_outage_duration_and_url():
    async def scenario():
        n = FakeNotifier()
        now = {"t": 1000.0}
        m = monitor(cfg(after=0.05, sends=2, repeat=0.05, message="down {seconds}s = {minutes} min ({url})",
                        restored="back after {minutes} min"), n, clock=lambda: now["t"])
        m.start()
        now["t"] += 600                                  # ten minutes pass
        await asyncio.sleep(0.07)
        now["t"] += 600                                  # still down at the second attempt
        await asyncio.sleep(0.1)
        now["t"] += 300                                  # 25 minutes in total
        m.set_connected(True)
        await asyncio.sleep(0.1)
        await m.aclose()
        return n.sent
    assert run_async(scenario()) == [f"down 600s = 10 min ({URL})", f"down 1200s = 20 min ({URL})",
                                     "back after 25 min"]


# ------------------------------------------------------------------ restored message

def test_restored_message_follows_the_lost_message():
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(after=0.05, sends=1), n)
        m.start()
        await asyncio.sleep(0.15)                        # "lost" has been sent
        m.set_connected(True)
        await asyncio.sleep(0.1)
        await m.aclose()
        return n.sent
    assert run_async(scenario()) == [f"LOST 0 {URL}", "BACK 0"]


def test_short_outage_is_completely_silent_no_lost_and_no_restored():
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(after=0.15), n)
        m.start()
        m.set_connected(True)
        m.set_connected(False)
        await asyncio.sleep(0.05)
        m.set_connected(True)                            # e.g. matterjs-server restarted quickly
        await asyncio.sleep(0.3)
        await m.aclose()
        return n.sent
    assert run_async(scenario()) == []


def test_restored_message_can_be_disabled():
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(after=0.05, sends=1, restored=None), n)
        m.start()
        await asyncio.sleep(0.15)
        m.set_connected(True)
        await asyncio.sleep(0.1)
        await m.aclose()
        return n.sent
    assert run_async(scenario()) == [f"LOST 0 {URL}"]


def test_link_returning_while_the_lost_mail_is_still_being_sent_keeps_the_order():
    async def scenario():
        n = FakeNotifier(delay=0.15)                     # a slow mail server
        m = monitor(cfg(after=0.05, sends=3, repeat=0.05), n)
        m.start()
        await asyncio.sleep(0.1)                         # threshold passed, first "lost" mail in flight
        m.set_connected(True)                            # link is back before it finished
        await asyncio.sleep(0.5)
        await m.aclose()
        return n.sent
    sent = run_async(scenario())
    assert sent == [f"LOST 0 {URL}", "BACK 0"]           # in-flight mail not cut off, no more repeats, right order


def test_failed_restored_message_is_logged_not_fatal(caplog):
    async def scenario():
        n = FakeNotifier()
        m = monitor(cfg(after=0.05, sends=1), n)
        m.start()
        await asyncio.sleep(0.15)
        n.fail = True
        m.set_connected(True)
        await asyncio.sleep(0.1)
        await m.aclose()
        return n.sent
    with caplog.at_level("ERROR"):
        assert len(run_async(scenario())) == 2
    assert "Failed to send restored message" in caplog.text


def test_flapping_gets_one_pair_per_real_outage():
    async def scenario():
        n = FakeNotifier()
        now = {"t": 0.0}
        m = monitor(cfg(after=0.05, sends=1, message="LOST {minutes}", restored="BACK {minutes}"), n,
                    clock=lambda: now["t"])
        m.start()
        await asyncio.sleep(0.12)
        now["t"] = 120
        m.set_connected(True)                            # outage 1: 2 minutes
        await asyncio.sleep(0.05)
        m.set_connected(False)                           # outage 2 starts
        now["t"] = 120
        await asyncio.sleep(0.12)
        now["t"] = 420
        m.set_connected(True)                            # outage 2: 5 minutes
        await asyncio.sleep(0.1)
        await m.aclose()
        return n.sent
    assert run_async(scenario()) == ["LOST 0", "BACK 2", "LOST 0", "BACK 5"]


# ------------------------------------------------------------------ client + daemon

def test_client_reports_connection_transitions_and_survives_a_failing_callback():
    port, server = free_port(), MockServer([])
    states = []

    def callback(connected):
        states.append(connected)
        raise RuntimeError("callback bug")     # must not break the client

    async def scenario():
        client = MatterClient(f"ws://127.0.0.1:{port}/ws", backoff_initial=0.05, backoff_max=0.1,
                              on_connection_change=callback)

        async def consume():
            async for _ in client.events():
                pass

        async with serve(server.handler, "127.0.0.1", port):
            task = asyncio.create_task(consume())
            await eventually(lambda: states == [True])
            await server.clients[0].close()    # link drops, client reconnects
            await eventually(lambda: states[:3] == [True, False, True])
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run_async(scenario())
    assert states[:3] == [True, False, True]   # up, down, up again - transitions only, no repeats


def write_mail_script(tmp_path):
    """Stand-in for the real e-mail script: appends its arguments to a file."""
    path = tmp_path / "mail.py"
    path.write_text("import json, sys\nopen(sys.argv[1], 'a').write(json.dumps(sys.argv[2:]) + '\\n')\n")
    return path


def read_calls(out):
    return [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []


def test_daemon_sends_lost_then_restored_over_a_real_outage(tmp_path):
    """End to end: server down at startup -> 'lost' mail; server comes up -> 'restored' mail."""
    out = tmp_path / "calls.txt"
    port = free_port()

    async def scenario():
        config = parse_config({
            "websocket_url": f"ws://127.0.0.1:{port}/ws",                 # nothing listening yet
            "thermostats": {"21": {"name": "Living"}}, "thermostat_history_file": None,
            "alert_script": [sys.executable, str(write_mail_script(tmp_path)), str(out), "--to", "me@x"],
            "connection_lost_alert_seconds": 0.2,
            "connection_lost_message": "LOST {url}",
            "connection_restored_message": "BACK after {seconds}s",
        })
        daemon = asyncio.create_task(run(config))
        for _ in range(60):                                               # wait for the "lost" mail
            await asyncio.sleep(0.05)
            if read_calls(out):
                break
        assert read_calls(out) == [["--to", "me@x", f"LOST ws://127.0.0.1:{port}/ws"]]

        async with serve(MockServer([]).handler, "127.0.0.1", port):      # matterjs-server comes up
            for _ in range(160):
                await asyncio.sleep(0.05)
                if len(read_calls(out)) >= 2:
                    break
        daemon.cancel()
        await asyncio.gather(daemon, return_exceptions=True)

    run_async(scenario())
    calls = read_calls(out)
    assert len(calls) == 2 and calls[0][-1].startswith("LOST") and calls[1][-1].startswith("BACK after ")
    assert calls[1][:2] == ["--to", "me@x"]


def test_no_script_run_while_the_connection_is_healthy(tmp_path):
    out = tmp_path / "calls.txt"

    async def scenario():
        port, server = free_port(), MockServer([])
        config = parse_config({
            "websocket_url": f"ws://127.0.0.1:{port}/ws",
            "thermostats": {"21": {}}, "thermostat_history_file": None,
            "alert_script": [sys.executable, str(write_mail_script(tmp_path)), str(out)],
            "connection_lost_alert_seconds": 0.3,
        })
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(config))
            await asyncio.sleep(0.8)                      # connected the whole time (> alert threshold)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    run_async(scenario())
    assert not out.exists()


def test_a_failing_script_does_not_crash_the_daemon(tmp_path, caplog):
    bad = tmp_path / "fail.py"
    bad.write_text("import sys; sys.stderr.write('smtp down'); sys.exit(1)")
    config = parse_config({
        "websocket_url": f"ws://127.0.0.1:{free_port()}/ws", "thermostats": {"21": {}},
        "thermostat_history_file": None,
        "alert_script": [sys.executable, str(bad)], "connection_lost_alert_seconds": 0.1,
        "connection_lost_max_sends": 2, "connection_lost_repeat_interval_seconds": 0.05,
    })

    async def scenario():
        daemon = asyncio.create_task(run(config))
        await asyncio.sleep(0.8)
        alive = not daemon.done()
        daemon.cancel()
        await asyncio.gather(daemon, return_exceptions=True)
        return alive

    with caplog.at_level("ERROR"):
        assert run_async(scenario())
    assert caplog.text.count("Failed to send alert for") == 2 and "smtp down" in caplog.text


def test_missing_script_is_flagged_at_startup(tmp_path, caplog):
    config = parse_config({
        "websocket_url": f"ws://127.0.0.1:{free_port()}/ws", "thermostats": {"21": {}},
        "thermostat_history_file": None, "alert_script": "definitely-not-installed-xyz",
    })

    async def scenario():
        daemon = asyncio.create_task(run(config))
        await asyncio.sleep(0.2)
        daemon.cancel()
        await asyncio.gather(daemon, return_exceptions=True)

    with caplog.at_level("ERROR"):
        run_async(scenario())
    assert "definitely-not-installed-xyz" in caplog.text and "not found" in caplog.text
