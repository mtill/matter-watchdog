"""End to end for plugs: mock matterjs-server <-> daemon <-> history / commands, and the plug CLI."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from websockets.asyncio.server import serve

from helpers import eventually
from matter_watchdog.app import run
from matter_watchdog.cli import main
from matter_watchdog.config import parse_config
from matter_watchdog.history import HistoryEntry, JsonlHistory
from test_integration import MockServer, free_port

PLUG = {"node_id": 50, "available": True,
        "attributes": {"1/6/0": True, "1/144/8": 61_500, "1/144/4": 231_400, "1/144/5": 266,
                       "1/145/1": {"energy": 12_345_678}}}
REMOTE = {"node_id": 30, "available": True, "attributes": {}}


def settings(port, **extra):
    return {"websocket_url": f"ws://127.0.0.1:{port}/ws", "plugs": {"50": {"name": "Garden plug"}},
            "plug_history_file": "plugs.jsonl", **extra}


def attribute_update(node, path, value):
    return json.dumps({"event": "attribute_updated", "data": [node, path, value]})


# ---------------------------------------------------------------- daemon

def test_daemon_records_a_plugs_state_and_measurements_to_its_history(tmp_path):
    port, server = free_port(), MockServer([PLUG])

    async def scenario():
        config = parse_config(settings(port, plug_history_min_interval_seconds=0), tmp_path)
        history = JsonlHistory(tmp_path / "plugs.jsonl")
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(config))
            await eventually(lambda: len(list(history.read())) >= 5)           # the snapshot: 5 values
            await server.clients[0].send(attribute_update(50, "1/144/8", 80_000))      # live: 80 W
            await server.clients[0].send(attribute_update(50, "1/6/0", False))         # switched off
            await eventually(lambda: [e.value for e in history.read(metric="on")] == [1, 0])
            await eventually(lambda: [e.value for e in history.read(metric="power_w")][-1:] == [80.0])
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)
            return {(e.metric, e.value) for e in history.read()}

    recorded = asyncio.run(scenario())
    assert {("on", 1), ("power_w", 61.5), ("voltage_v", 231.4), ("current_a", 0.266),
            ("energy_kwh", 12.345678), ("power_w", 80.0), ("on", 0)} <= recorded


def test_a_remote_press_switches_the_plug_by_its_reported_state(tmp_path):
    port, server = free_port(), MockServer([PLUG, REMOTE])
    press = json.dumps({"event": "node_event", "data": {
        "node_id": 30, "endpoint_id": 3, "cluster_id": 59, "event_id": 6, "event_number": 1,
        "data": {"totalNumberOfPressesCounted": 1}}})

    async def scenario():
        config = parse_config(settings(
            port, plug_history_file=None, remotes={"30": {"name": "Wheel", "channels": {"1": {"plugs": [50]}}}}))
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(config))
            await eventually(lambda: server.clients)
            await asyncio.sleep(0.3)                                           # the snapshot says: plug is on
            await server.clients[0].send(press)
            await eventually(lambda: server.commands)
            await server.clients[0].send(attribute_update(50, "1/6/0", False))   # ... now it is off
            await server.clients[0].send(press.replace('"event_number": 1', '"event_number": 2'))
            await eventually(lambda: len(server.commands) == 2)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())
    assert [(c["node_id"], c["cluster_id"], c["command_name"]) for c in server.commands] == [
        (50, 6, "Off"), (50, 6, "On")]


def test_a_plug_going_offline_is_a_watched_device(tmp_path):
    import sys

    from test_connection_monitor import read_calls, write_mail_script

    out = tmp_path / "calls.txt"
    port, server = free_port(), MockServer([PLUG])

    async def scenario():
        config = parse_config(settings(
            port, plug_history_file=None,
            alert_script=[sys.executable, str(write_mail_script(tmp_path)), str(out)],
            connection_lost_alert_seconds=None, node_offline_alert_seconds=0.2,
            node_offline_message="OFFLINE {name}", node_online_message="ONLINE {name}"))
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(config))
            await eventually(lambda: server.clients)
            await asyncio.sleep(0.2)
            await server.clients[0].send(json.dumps({"event": "node_updated", "data": {
                "node_id": 50, "available": False, "attributes": {}}}))
            await eventually(lambda: len(read_calls(out)) >= 1, timeout=5)
            await server.clients[0].send(json.dumps({"event": "node_updated", "data": {
                "node_id": 50, "available": True, "attributes": PLUG["attributes"]}}))
            await eventually(lambda: len(read_calls(out)) >= 2, timeout=5)
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)

    asyncio.run(scenario())
    assert read_calls(out) == [["OFFLINE Garden plug"], ["ONLINE Garden plug"]]


# ---------------------------------------------------------------- CLI

def cli(tmp_path, nodes, *argv, **extra):
    port, server = free_port(), MockServer(nodes)

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            path = tmp_path / "config.json"
            path.write_text(json.dumps(settings(port, **extra)))
            return await asyncio.get_running_loop().run_in_executor(None, main, ["--config", str(path), *argv])

    return asyncio.run(scenario()), server


def test_plug_status_shows_state_and_measurements(tmp_path, capsys):
    off = {"node_id": 51, "available": False, "attributes": {}}
    code, _ = cli(tmp_path, [PLUG, off], "plug", "status", plugs={"50": {"name": "Garden plug"}, "51": {"name": "Shed"}})
    assert code == 0
    out = capsys.readouterr().out
    assert "Garden plug" in out and " on " in out
    for expected in ("61.5 W", "231.4 V", "0.266 A", "12.3457 kWh"):
        assert expected in out
    assert "Shed" in out and "OFFLINE" in out


def test_plug_status_without_data_says_so(tmp_path, capsys):
    code, _ = cli(tmp_path, [], "plug", "status")
    assert code == 0 and "no data from server" in capsys.readouterr().out


@pytest.mark.parametrize("verb,expected", [("on", "On"), ("off", "Off"), ("toggle", "Toggle")])
def test_plug_on_off_toggle(tmp_path, capsys, verb, expected):
    code, server = cli(tmp_path, [PLUG], "plug", verb, "50")
    assert code == 0 and [(c["node_id"], c["cluster_id"], c["command_name"]) for c in server.commands] == [
        (50, 6, expected)]
    assert "Sent to plug 50" in capsys.readouterr().out


def test_unknown_plug_is_a_clean_error(tmp_path, capsys):
    code, server = cli(tmp_path, [PLUG], "plug", "on", "99")
    assert code == 1 and server.commands == []
    assert "not a configured plug" in capsys.readouterr().err


def seed_history(tmp_path):
    history = JsonlHistory(tmp_path / "plugs.jsonl")
    now = datetime.now(timezone.utc)
    for age_h, metric, value in [(30, "power_w", 10.0), (5, "power_w", 61.5), (4, "on", 1), (3, "energy_kwh", 12.3)]:
        history.record(HistoryEntry(now - timedelta(hours=age_h), 50, "Garden plug", metric, value))


def test_plug_history_table_filter_and_csv(tmp_path, capsys):
    seed_history(tmp_path)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(settings(1)))
    assert main(["--config", str(cfg), "plug", "history"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3                       # last 24 h: the 30 h old row is out

    assert main(["--config", str(cfg), "plug", "history", "50", "--since", "48h", "--metric", "power_w"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and all("power_w" in line for line in lines)

    assert main(["--config", str(cfg), "plug", "history", "--since", "48h", "--csv"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "timestamp,node_id,name,metric,value" and len(out) == 5


def test_plug_history_errors(tmp_path, capsys):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(settings(1, plug_history_file=None)))
    assert main(["--config", str(cfg), "plug", "history"]) == 1
    assert "disabled" in capsys.readouterr().err
    cfg.write_text(json.dumps(settings(1)))
    assert main(["--config", str(cfg), "plug", "history", "--since", "soon"]) == 1
    assert "invalid --since" in capsys.readouterr().err
    with pytest.raises(SystemExit) as info:
        main(["--config", str(cfg), "plug", "history", "--metric", "bogus"])
    assert info.value.code == 2
