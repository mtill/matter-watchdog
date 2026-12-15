import asyncio
import json

from websockets.asyncio.server import serve

from helpers import eventually
from matter_watchdog.alarm import AlarmManager
from matter_watchdog.app import run
from matter_watchdog.config import parse_config
from matter_watchdog.dispatch import EventDispatcher
from matter_watchdog.history import JsonlHistory
from matter_watchdog.protocol import AttributeUpdate, SensorEvent

from test_integration import MockServer, free_port


def test_failing_handler_is_isolated_and_logged(caplog):
    seen = []

    def broken(event):
        raise RuntimeError("bug in handler")

    d = EventDispatcher(
        sensor_handlers=[broken, seen.append],      # the second one must still run
        attribute_handlers=[broken, seen.append],
    )
    with caplog.at_level("ERROR"):
        d.dispatch(SensorEvent(1, False))
        d.dispatch(AttributeUpdate(2, 1, 513, 0, 2000))
        d.dispatch(SensorEvent(1, True))            # and the dispatcher keeps working afterwards
    assert seen == [SensorEvent(1, False), AttributeUpdate(2, 1, 513, 0, 2000), SensorEvent(1, True)]
    failures = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(failures) == 3 and all("Handler broken failed" in r.getMessage() for r in failures)


def test_daemon_survives_a_crashing_handler(tmp_path, monkeypatch, caplog):
    """Regression: a bug in the alarm handler used to terminate the whole daemon."""
    nodes = [{"node_id": 12, "attributes": {"1/69/0": True}},
             {"node_id": 21, "attributes": {"1/513/0": 2150}}]
    port, server = free_port(), MockServer(nodes)
    cfg = parse_config(
        {"websocket_url": f"ws://127.0.0.1:{port}/ws", "buzzer_host": "h", "buzzer_port": 1,
         "default_payload": "X", "default_max_tcp_sends": 1, "nodes": {"12": {}},
         "thermostats": {"21": {"name": "Living"}}, "thermostat_history_file": "h.jsonl"},
        tmp_path,
    )

    def boom(self, event):
        raise RuntimeError("bug in alarm handler")

    monkeypatch.setattr(AlarmManager, "handle_event", boom)

    async def scenario():
        async with serve(server.handler, "127.0.0.1", port):
            daemon = asyncio.create_task(run(cfg))
            await eventually(lambda: "bug in alarm handler" in caplog.text)   # snapshot -> handler crashes
            await server.clients[0].send(json.dumps(         # a later live update ...
                {"event": "attribute_updated", "data": [21, "1/513/18", 2200]}))
            history = JsonlHistory(tmp_path / "h.jsonl")
            await eventually(lambda: 22.0 in [e.value for e in history.read(metric="heating_setpoint")])
            alive = not daemon.done()
            daemon.cancel()
            await asyncio.gather(daemon, return_exceptions=True)
            return alive

    with caplog.at_level("ERROR"):
        alive = asyncio.run(scenario())
    assert alive
    assert "bug in alarm handler" in caplog.text
    setpoints = [e.value for e in JsonlHistory(tmp_path / "h.jsonl").read(metric="heating_setpoint")]
    assert 22.0 in setpoints                                 # ... is still processed


def test_availability_and_connection_handlers_are_routed_and_isolated(caplog):
    from matter_watchdog.protocol import NodeAvailability

    avail, conn = [], []

    def broken(_):
        raise RuntimeError("bug")

    d = EventDispatcher(availability_handlers=[broken, avail.append],
                        connection_handlers=[broken, conn.append])
    with caplog.at_level("ERROR"):
        d.dispatch(NodeAvailability(1, False))
        d.dispatch_connection(True)
        d.dispatch_connection(False)
    assert avail == [NodeAvailability(1, False)] and conn == [True, False]
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 3


def test_events_without_handlers_are_simply_dropped():
    EventDispatcher().dispatch(SensorEvent(1, True))
    EventDispatcher().dispatch_connection(True)
