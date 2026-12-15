import asyncio
import json
import sys

from websockets.asyncio.server import serve

from helpers import eventually
from matter_watchdog.app import run
from matter_watchdog.availability import AvailabilityMonitor, watched_node_names
from matter_watchdog.config import NodeOfflineConfig, parse_config
from matter_watchdog.protocol import NodeAvailability
from test_connection_monitor import FakeNotifier, read_calls, write_mail_script
from test_integration import MockServer, free_port

NAMES = {12: "Front door", 21: "Living room"}


def offline_cfg(after=0.1, message="{name}|{node_id}|{minutes}", restored="back {name}"):
    return NodeOfflineConfig(after=after, message=message, restored_message=restored)


def monitor(notifier, **kw):
    return AvailabilityMonitor(offline_cfg(**kw), notifier, NAMES)


def test_offline_alert_then_online_message():
    async def scenario():
        n = FakeNotifier()
        m = monitor(n)
        m.handle_event(NodeAvailability(12, False))
        await asyncio.sleep(0.05)
        before = list(n.sent)                               # within the grace period: silent
        await asyncio.sleep(0.12)
        m.handle_event(NodeAvailability(12, True))
        await asyncio.sleep(0.05)
        await m.aclose()
        return before, n.sent
    before, sent = asyncio.run(scenario())
    assert before == [] and sent == ["Front door|12|0", "back Front door"]


def test_short_blip_and_repeated_reports_are_silent_or_single():
    async def scenario():
        n = FakeNotifier()
        m = monitor(n, after=0.15)
        m.handle_event(NodeAvailability(12, False))
        await asyncio.sleep(0.05)
        m.handle_event(NodeAvailability(12, True))           # back before the threshold
        m.handle_event(NodeAvailability(21, False))
        for _ in range(5):                                   # node_updated keeps repeating "offline"
            await asyncio.sleep(0.04)
            m.handle_event(NodeAvailability(21, False))
        await asyncio.sleep(0.1)
        await m.aclose()
        return n.sent
    assert asyncio.run(scenario()) == ["Living room|21|0"]    # one alert for the real outage only


def test_devices_are_tracked_independently_and_unknown_nodes_ignored():
    async def scenario():
        n = FakeNotifier()
        m = monitor(n)
        m.handle_event(NodeAvailability(12, False))
        m.handle_event(NodeAvailability(21, False))
        m.handle_event(NodeAvailability(999, False))         # not one of ours
        await asyncio.sleep(0.2)
        m.handle_event(NodeAvailability(21, True))
        await asyncio.sleep(0.05)
        await m.aclose()
        return sorted(n.sent)
    assert asyncio.run(scenario()) == ["Front door|12|0", "Living room|21|0", "back Living room"]


def test_websocket_outage_suspends_pending_alerts_but_keeps_sent_ones():
    async def scenario():
        n = FakeNotifier()
        m = monitor(n, after=0.15)
        m.handle_event(NodeAvailability(12, False))
        await asyncio.sleep(0.2)                             # 12: alert sent
        m.handle_event(NodeAvailability(21, False))          # 21: countdown running ...
        m.set_connected(False)                               # ... but now we are blind: state unknown
        await asyncio.sleep(0.3)
        after_blind = list(n.sent)                           # 21 must NOT be reported from stale knowledge
        m.set_connected(True)
        m.handle_event(NodeAvailability(12, True))           # fresh state after reconnecting
        await asyncio.sleep(0.05)
        await m.aclose()
        return after_blind, n.sent
    after_blind, sent = asyncio.run(scenario())
    assert after_blind == ["Front door|12|0"]
    assert sent == ["Front door|12|0", "back Front door"]


def test_watched_names_cover_sensors_window_sensors_and_thermostats():
    cfg = parse_config({
        "websocket_url": "ws://x", "buzzer_host": "h", "buzzer_port": 1, "default_payload": "B",
        "default_max_tcp_sends": 1, "nodes": {"12": {"name": "Front door"}},
        "thermostats": {"21": {"name": "Living", "window_sensors": [12, 13]}},
    })
    assert watched_node_names(cfg) == {12: "Front door", 13: "window sensor 13", 21: "Living"}


def test_daemon_sends_offline_and_online_mails_from_node_updated_frames(tmp_path):
    out = tmp_path / "calls.txt"
    nodes = [{"node_id": 21, "available": True, "attributes": {"1/513/0": 2100}}]
    port, server = free_port(), MockServer(nodes)

    async def push(available):
        await server.clients[0].send(json.dumps({
            "event": "node_updated",
            "data": {"node_id": 21, "available": available, "attributes": {"1/513/0": 2100}}}))

    async def scenario():
        config = parse_config({
            "websocket_url": f"ws://127.0.0.1:{port}/ws", "thermostat_history_file": None,
            "thermostats": {"21": {"name": "Living room"}},
            "alert_script": [sys.executable, str(write_mail_script(tmp_path)), str(out)],
            "connection_lost_alert_seconds": None,
            "node_offline_alert_seconds": 0.2,
            "node_offline_message": "OFFLINE {name} ({node_id})", "node_online_message": "ONLINE {name}",
        })
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(config))
            await eventually(lambda: server.clients)
            await asyncio.sleep(0.2)
            await push(False)                                # valve drops off the network
            await eventually(lambda: len(read_calls(out)) >= 1, timeout=5)
            await push(True)                                 # and comes back
            await eventually(lambda: len(read_calls(out)) >= 2, timeout=5)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())
    assert read_calls(out) == [["OFFLINE Living room (21)"], ["ONLINE Living room"]]


def test_watched_names_include_lights_plugs_and_remotes():
    cfg = parse_config({
        "websocket_url": "ws://x", "lights": {"40": {"name": "Bulb"}}, "plugs": {"50": {"name": "Garden plug"}},
        "remotes": {"30": {"name": "Wheel", "channels": {"1": {"lights": [40], "plugs": [50]}}}}})
    assert watched_node_names(cfg) == {40: "Bulb", 50: "Garden plug", 30: "Wheel"}
