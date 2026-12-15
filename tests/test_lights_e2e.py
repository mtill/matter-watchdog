"""End to end: mock matterjs-server <-> daemon <-> bulb commands, and the CLI commands."""

import asyncio
import json
import sys

import pytest
from websockets.asyncio.server import serve

from helpers import eventually
from matter_watchdog.app import run
from matter_watchdog.cli import main
from matter_watchdog.cli_lights import describe_endpoint
from matter_watchdog.config import parse_config
from test_connection_monitor import read_calls, write_mail_script
from test_integration import MockServer, free_port

BULB = {"node_id": 40, "available": True,
        "attributes": {"1/6/0": True, "1/8/0": 127, "1/768/7": 370, "1/768/8": 2,
                       "1/768/16395": 154, "1/768/16396": 455}}
REMOTE_NODE = {"node_id": 30, "available": True, "attributes": {}}


def settings(port, **extra):
    return {"websocket_url": f"ws://127.0.0.1:{port}/ws",
            "lights": {"40": {"name": "Living bulb"}},
            "remotes": {"30": {"name": "Living remote", "channels": {"1": {"lights": [40]}}}}, **extra}


def node_event(endpoint, event_id, number, count=None):
    data = {} if count is None else {"totalNumberOfPressesCounted": count, "currentNumberOfPressesCounted": count}
    return json.dumps({"event": "node_event", "data": {
        "node_id": 30, "endpoint_id": endpoint, "cluster_id": 59, "event_id": event_id,
        "event_number": number, "data": data}})


def test_remote_events_control_the_bulb_through_the_daemon():
    port, server = free_port(), MockServer([BULB, REMOTE_NODE])

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(parse_config(settings(port))))
            await eventually(lambda: server.clients)
            await asyncio.sleep(0.3)                                       # snapshot processed: bulb is known "on"
            client = server.clients[0]
            await client.send(node_event(1, 1, number=1))                  # wheel: first notch up
            await client.send(node_event(1, 5, number=2, count=3))         # ... ongoing, 3 notches so far
            await client.send(node_event(3, 6, number=3, count=1))         # press button: single press
            await eventually(lambda: len(server.commands) >= 3)
            await client.send(node_event(3, 6, number=3, count=1))         # a replay of the same event: ignored
            await asyncio.sleep(0.2)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())
    assert [(c["cluster_id"], c["command_name"]) for c in server.commands] == [
        (8, "StepWithOnOff"), (8, "StepWithOnOff"), (6, "Off")]            # single press: bulb was on -> off
    first, second = server.commands[0], server.commands[1]
    assert (first["node_id"], first["endpoint_id"], first["payload"]["stepSize"]) == (40, 1, 13)
    assert second["payload"]["stepSize"] == 26                              # 3 notches so far, 1 already applied


def test_a_remote_that_goes_offline_is_reported_by_mail(tmp_path):
    """A dead remote battery must not go unnoticed: the remote is a watched device."""
    out = tmp_path / "calls.txt"
    port, server = free_port(), MockServer([BULB, REMOTE_NODE])

    async def scenario():
        config = parse_config(settings(
            port, alert_script=[sys.executable, str(write_mail_script(tmp_path)), str(out)],
            connection_lost_alert_seconds=None, node_offline_alert_seconds=0.2,
            node_offline_message="OFFLINE {name}", node_online_message=None))
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(config))
            await eventually(lambda: server.clients)
            await asyncio.sleep(0.2)
            await server.clients[0].send(json.dumps({"event": "node_updated", "data": {
                "node_id": 30, "available": False, "attributes": {}}}))
            await server.clients[0].send(json.dumps({"event": "node_updated", "data": {
                "node_id": 40, "available": False, "attributes": {}}}))
            await eventually(lambda: len(read_calls(out)) >= 2, timeout=5)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())
    assert sorted(read_calls(out)) == [["OFFLINE Living bulb"], ["OFFLINE Living remote"]]


# ---------------------------------------------------------------- CLI

def write_config(tmp_path, port, **extra):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(settings(port, **extra)))
    return str(path)


def cli(tmp_path, nodes, *argv, port=None):
    """Run the CLI against a mock server; returns (exit code, server)."""
    port, server = port or free_port(), MockServer(nodes)

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            cfg = write_config(tmp_path, port)
            return await asyncio.get_running_loop().run_in_executor(None, main, ["--config", cfg, *argv])

    return asyncio.run(scenario()), server


def test_light_status(tmp_path, capsys):
    off_bulb = {"node_id": 41, "available": False, "attributes": {}}
    config = tmp_path / "c.json"
    port, server = free_port(), MockServer([BULB, off_bulb])

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            cfg = settings(port)
            cfg["lights"]["41"] = {"name": "Offline bulb"}
            config.write_text(json.dumps(cfg))
            return await asyncio.get_running_loop().run_in_executor(
                None, main, ["--config", str(config), "light", "status"])

    assert asyncio.run(scenario()) == 0
    out = capsys.readouterr().out
    assert "Living bulb" in out and "on" in out and "50%" in out and "2703 K" in out and "white" in out
    assert "Offline bulb" in out and "OFFLINE" in out


@pytest.mark.parametrize("verb,expected", [("on", "On"), ("off", "Off"), ("toggle", "Toggle")])
def test_light_on_off_toggle(tmp_path, capsys, verb, expected):
    code, server = cli(tmp_path, [BULB], "light", verb, "40")
    assert code == 0 and [c["command_name"] for c in server.commands] == [expected]
    assert "Sent to light 40" in capsys.readouterr().out


def test_light_set_brightness_and_white(tmp_path):
    code, server = cli(tmp_path, [BULB], "light", "set", "40", "--kelvin", "2700", "--brightness", "40")
    assert code == 0
    assert [c["command_name"] for c in server.commands] == ["MoveToColorTemperature", "MoveToLevelWithOnOff"]
    assert server.commands[0]["payload"]["colorTemperatureMireds"] == 370
    assert server.commands[1]["payload"]["level"] == 102                      # 40 % of 254


def test_light_set_colour(tmp_path):
    code, server = cli(tmp_path, [BULB], "light", "set", "40", "--rgb", "#ff0000")
    assert code == 0 and [c["command_name"] for c in server.commands] == ["MoveToColor"]


@pytest.mark.parametrize("argv,message", [
    (["light", "set", "40"], "at least one"),
    (["light", "set", "40", "--brightness", "150"], "between 1 and 100"),
    (["light", "set", "40", "--rgb", "red"], "colour"),
    (["light", "on", "99"], "not a configured light"),
])
def test_light_command_errors_are_clean_and_send_nothing(tmp_path, capsys, argv, message):
    code, server = cli(tmp_path, [BULB], *argv)
    assert code == 1 and server.commands == []
    assert message in capsys.readouterr().err


def test_light_set_rejects_kelvin_together_with_rgb(tmp_path):
    with pytest.raises(SystemExit) as info:
        cli(tmp_path, [BULB], "light", "set", "40", "--kelvin", "2700", "--rgb", "ff0000")
    assert info.value.code == 2


def test_remote_monitor_prints_events_and_says_which_control_they_are(tmp_path, capsys):
    port, server = free_port(), MockServer([REMOTE_NODE])

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            cfg = write_config(tmp_path, port)
            loop = asyncio.get_running_loop()
            monitor = loop.run_in_executor(None, main, ["--config", cfg, "remote", "monitor", "--duration", "1.5"])
            await eventually(lambda: server.clients)
            await asyncio.sleep(0.3)
            for frame in (node_event(1, 1, 1), node_event(2, 5, 2, count=4), node_event(3, 6, 3, count=2),
                          node_event(9, 1, 4)):
                await server.clients[0].send(frame)
            return await monitor

    assert asyncio.run(scenario()) == 0
    out = capsys.readouterr().out
    assert "Listening for remote events" in out
    assert "endpoint 1  InitialPress  [scroll UP (brightness)]" in out
    assert "endpoint 2  MultiPressOngoing  count=4  [scroll DOWN (brightness)]" in out
    assert "endpoint 3  MultiPressComplete  count=2  [press button]" in out
    assert "endpoint 9  InitialPress  [endpoint not used in the config]" in out


def test_describe_endpoint():
    cfg = parse_config(settings(1))
    assert describe_endpoint(cfg, 30, 1) == "scroll UP (brightness)"
    assert describe_endpoint(cfg, 30, 3) == "press button"
    assert describe_endpoint(cfg, 30, 8) == "endpoint not used in the config"
    assert describe_endpoint(cfg, 5, 1) == "not a configured remote"
