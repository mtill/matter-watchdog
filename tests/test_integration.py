"""End-to-end against a mock matterjs-server (python-matter-server wire contract)."""

import asyncio
import json
import socket

import pytest
from helpers import eventually
from websockets.asyncio.server import serve

from matter_watchdog.cli import main
from matter_watchdog.config import parse_config
from matter_watchdog.app import run
from matter_watchdog.history import JsonlHistory

NODES = [{"node_id": 21, "attributes": {"1/513/0": 2150, "1/513/18": 2000, "1/513/28": 4,
                                        "1/513/22": 2800}}]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockServer:
    def __init__(self, nodes=None):
        self.nodes = NODES if nodes is None else nodes
        self.writes = []
        self.commands = []
        self.clients = []

    async def handler(self, ws):
        self.clients.append(ws)
        async for raw in ws:
            msg = json.loads(raw)
            cmd, args = msg["command"], msg.get("args", {})
            if cmd in ("start_listening", "get_nodes"):
                reply = {"message_id": msg["message_id"], "result": self.nodes}
            elif cmd == "device_command":
                self.commands.append(args)
                reply = {"message_id": msg["message_id"], "result": None}
            elif cmd == "write_attribute":
                self.writes.append(args)
                reply = {"message_id": msg["message_id"], "result": [{"status": 0}]}
            else:
                reply = {"message_id": msg["message_id"], "error_code": 9, "details": "InvalidCommand"}
            await ws.send(json.dumps(reply))


def write_config(tmp_path, port):
    cfg = {"websocket_url": f"ws://127.0.0.1:{port}/ws",
           "thermostats": {"21": {"name": "Living room"}},
           "thermostat_history_file": "hist.jsonl"}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    return path


def test_cli_status_and_set(tmp_path, capsys):
    port, server = free_port(), MockServer()

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            path = write_config(tmp_path, port)
            loop = asyncio.get_running_loop()
            rc1 = await loop.run_in_executor(None, main, ["--config", str(path), "thermostat", "status"])
            rc2 = await loop.run_in_executor(None, main, ["--config", str(path), "thermostat", "set", "21", "21.5"])
            rc3 = await loop.run_in_executor(None, main, ["--config", str(path), "thermostat", "set", "21", "29"])
            return rc1, rc2, rc3

    assert asyncio.run(scenario()) == (0, 0, 1)
    out = capsys.readouterr()
    assert "21.5 C" in out.out and "20 C" in out.out and "heat" in out.out
    assert server.writes == [{"node_id": 21, "attribute_path": "1/513/18", "value": 2150}]
    assert "outside the allowed range" in out.err  # 29 > device max of 28


def test_daemon_traces_snapshot_and_live_updates(tmp_path):
    port, server = free_port(), MockServer()

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            config = parse_config(json.loads(write_config(tmp_path, port).read_text()), tmp_path)
            history = JsonlHistory(tmp_path / "hist.jsonl")
            daemon = asyncio.create_task(run(config))
            await eventually(lambda: list(history.read(metric="heating_setpoint")))    # from the snapshot
            await server.clients[0].send(json.dumps(
                {"event": "attribute_updated", "data": [21, "1/513/18", 2200]}))
            await eventually(lambda: len(list(history.read(metric="heating_setpoint"))) == 2)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())
    entries = [(e.metric, e.value) for e in JsonlHistory(tmp_path / "hist.jsonl").read()]
    assert ("temperature", 21.5) in entries            # baseline from snapshot
    assert ("heating_setpoint", 20.0) in entries
    assert ("heating_setpoint", 22.0) in entries       # live update


def test_daemon_lowers_thermostat_while_window_is_open(tmp_path):
    nodes = NODES + [{"node_id": 12, "attributes": {"1/69/0": False}}]  # window already open
    port, server = free_port(), MockServer(nodes)
    cfg = {"websocket_url": f"ws://127.0.0.1:{port}/ws",
           "thermostats": {"21": {"name": "Living room", "min_setpoint": 8,
                                  "window_sensors": [12], "window_open_delay_seconds": 0.1,
                                  "window_repeat_interval_seconds": 0.1}},
           "thermostat_history_file": None}

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(parse_config(cfg, tmp_path)))
            await eventually(lambda: len(server.writes) >= 3)                      # lowered, repeatedly
            while_open = len(server.writes)
            await server.clients[0].send(json.dumps(
                {"event": "attribute_updated", "data": [12, "1/69/0", True]}))   # window closed
            await eventually(lambda: server.writes[-1]["value"] == 2000)         # previous setpoint restored
            at_close = len(server.writes)
            await asyncio.sleep(0.3)                                             # ... and then nothing more
            after = len(server.writes)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)
            return while_open, at_close, after

    while_open, at_close, after = asyncio.run(scenario())
    assert while_open >= 3 and after == at_close
    values = [w["value"] for w in server.writes]
    assert set(values[:-1]) == {800}                          # 8.0 degC, the configured minimum
    assert values[-1] == 2000 and values.count(2000) == 1     # restored once to the previous 20.0 degC
    assert all(w["attribute_path"] == "1/513/18" for w in server.writes)
    assert json.loads((tmp_path / "watchdog_state.json").read_text())["previous_setpoints"] == {}


def test_sensor_state_arriving_in_node_updated_after_a_server_restart_arms_the_alarm(tmp_path):
    """matterjs-server sends a node's first values after a restart inside node_updated.

    Before: the snapshot only has stale cached values for the (unavailable) node - they must be
    ignored. Then node_updated reports the door OPEN -> the alarm must start and reach the buzzer.
    """
    from helpers import eventually

    received = []

    async def buzzer(reader, writer):
        received.append((await reader.readline()).decode().strip())
        writer.close()

    nodes = [{"node_id": 12, "available": False, "attributes": {"1/69/0": True}}]   # stale "closed"
    port, server = free_port(), MockServer(nodes)

    async def scenario():
        srv = await asyncio.start_server(buzzer, "127.0.0.1", 0)
        config = parse_config({
            "websocket_url": f"ws://127.0.0.1:{port}/ws",
            "buzzer_host": "127.0.0.1", "buzzer_port": srv.sockets[0].getsockname()[1],
            "default_payload": "BUZZ", "default_max_tcp_sends": 1,
            "nodes": {"12": {"name": "Front door", "alert_timeout_seconds": 0.2}},
        })
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(config))
            await eventually(lambda: server.clients)
            await asyncio.sleep(0.4)
            quiet_before = list(received)                       # stale data must not have done anything
            await server.clients[0].send(json.dumps({
                "event": "node_updated",
                "data": {"node_id": 12, "available": True, "attributes": {"1/69/0": False}}}))
            await eventually(lambda: received, timeout=5)       # door open -> alarm after 0.2 s
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)
        srv.close()
        await srv.wait_closed()
        return quiet_before

    assert asyncio.run(scenario()) == []
    assert received == ["BUZZ"]
