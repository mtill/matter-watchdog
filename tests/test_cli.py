from datetime import datetime, timedelta, timezone

import pytest

from matter_watchdog.cli import build_parser
from matter_watchdog.cli_history import parse_since

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def test_parse_since():
    assert parse_since("90m", NOW) == NOW - timedelta(minutes=90)
    assert parse_since("7d", NOW) == NOW - timedelta(days=7)
    assert parse_since("2026-12-01T08:00:00+00:00", NOW) == datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_since("yesterday", NOW)


def test_parser():
    p = build_parser()
    assert p.parse_args([]).command is None  # defaults to run
    a = p.parse_args(["--config", "c.json", "thermostat", "set", "21", "20.5"])
    assert (a.action, a.node, a.celsius) == ("set", 21, 20.5)
    a = p.parse_args(["thermostat", "history", "21", "--since", "3d", "--csv"])
    assert (a.node, a.since, a.csv) == (21, "3d", True)


# ---------------------------------------------------------------- command behaviour (history, errors, status)

import asyncio  # noqa: E402
import csv  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402

from websockets.asyncio.server import serve  # noqa: E402

from matter_watchdog.cli import main  # noqa: E402
from matter_watchdog.history import HistoryEntry, JsonlHistory  # noqa: E402
from test_integration import MockServer, free_port  # noqa: E402


def write_config(tmp_path, port=1, **extra):
    cfg = {"websocket_url": f"ws://127.0.0.1:{port}/ws",
           "thermostats": {"21": {"name": "Living room"}, "22": {"name": "Bedroom"}},
           "thermostat_history_file": "hist.jsonl", **extra}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    return str(path)


def seed_history(tmp_path):
    h = JsonlHistory(tmp_path / "hist.jsonl")
    now = datetime.now(timezone.utc)
    for age_h, node, metric, value in [(30, 21, "temperature", 19.5), (5, 21, "temperature", 20.5),
                                       (4, 21, "heating_setpoint", 21.0), (3, 22, "temperature", 18.0)]:
        h.record(HistoryEntry(now - timedelta(hours=age_h), node, f"n{node}", metric, value))


def test_history_table_filters_by_node_metric_and_age(tmp_path, capsys):
    seed_history(tmp_path)
    cfg = write_config(tmp_path)
    assert main(["--config", cfg, "thermostat", "history"]) == 0                  # default: last 24 h
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 3 and "19.5" not in "".join(out)                           # the 30 h old row is excluded

    assert main(["--config", cfg, "thermostat", "history", "21", "--since", "48h"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3                         # node 21: three rows

    assert main(["--config", cfg, "thermostat", "history", "--since", "48h", "--metric", "heating_setpoint"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and "heating_setpoint" in lines[0] and "21.0" in lines[0]


def test_history_csv_output_is_real_csv(tmp_path, capsys):
    seed_history(tmp_path)
    assert main(["--config", write_config(tmp_path), "thermostat", "history", "--since", "48h", "--csv"]) == 0
    rows = list(csv.reader(io.StringIO(capsys.readouterr().out)))
    assert rows[0] == ["timestamp", "node_id", "name", "metric", "value"] and len(rows) == 5


def test_history_error_paths(tmp_path, capsys):
    cfg = write_config(tmp_path)
    assert main(["--config", cfg, "thermostat", "history", "--since", "yesterday"]) == 1
    assert "invalid --since" in capsys.readouterr().err
    assert main(["--config", write_config(tmp_path, thermostat_history_file=None), "thermostat", "history"]) == 1
    assert "disabled" in capsys.readouterr().err


def test_bad_config_and_bad_arguments_are_reported_not_crashes(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "missing.json"), "thermostat", "status"]) == 2
    assert "Configuration error" in capsys.readouterr().err
    bad = tmp_path / "bad.json"
    bad.write_text('{"websocket_url": "ws://x", "thermostats": {"1": {"min_setpoint": 30, "max_setpoint": 5}}}')
    assert main(["--config", str(bad), "thermostat", "status"]) == 2
    with pytest.raises(SystemExit) as exit_info:                                   # argparse rejects it up front
        main(["--log-level", "LOUD", "thermostat", "status"])
    assert exit_info.value.code == 2


def test_unreachable_server_is_a_clean_error(tmp_path, capsys):
    assert main(["--config", write_config(tmp_path, port=free_port()), "thermostat", "status"]) == 1
    assert "Could not talk to matterjs-server" in capsys.readouterr().err


def test_status_marks_offline_devices_and_set_rejects_unknown_nodes(tmp_path, capsys):
    nodes = [{"node_id": 21, "available": True, "attributes": {"1/513/0": 2100, "1/513/18": 2000}},
             {"node_id": 22, "available": False, "attributes": {"1/513/0": 1800}}]
    port, server = free_port(), MockServer(nodes)

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            cfg = write_config(tmp_path, port)
            loop = asyncio.get_running_loop()
            return [await loop.run_in_executor(None, main, ["--config", cfg, *argv]) for argv in (
                ["thermostat", "status"], ["thermostat", "set", "99", "20"])]

    assert asyncio.run(scenario()) == [0, 1]
    captured = capsys.readouterr()
    assert "21.0 C" not in captured.out and "21 C" in captured.out                # node 21 shows its data
    assert "OFFLINE" in captured.out and "Bedroom" in captured.out                # node 22 is flagged
    assert "not a configured thermostat" in captured.err and server.writes == []
