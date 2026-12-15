import asyncio
import json

import pytest

from matter_watchdog.client import Connection, MatterCommandError, NotConnectedError
from matter_watchdog.protocol import AttributeUpdate, SensorEvent


class FakeWS:
    def __init__(self):
        self.sent = []
        self.inbox: asyncio.Queue = asyncio.Queue()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def push(self, obj):
        self.inbox.put_nowait(json.dumps(obj))

    def fail_stream(self, exc):
        self.inbox.put_nowait(exc)

    def close_stream(self):
        self.inbox.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item


def run(coro):
    return asyncio.run(coro)


def test_request_response_correlation():
    async def scenario():
        ws = FakeWS()
        conn = Connection(ws)
        task = asyncio.create_task(conn.request("write_attribute", {"node_id": 21}))
        await asyncio.sleep(0)
        sent = ws.sent[0]
        assert sent["command"] == "write_attribute" and sent["args"] == {"node_id": 21}
        ws.push({"message_id": sent["message_id"], "result": [{"ok": 1}]})
        result = await task
        await conn.aclose()
        return result
    assert run(scenario()) == [{"ok": 1}]


def test_error_response_raises():
    async def scenario():
        ws = FakeWS()
        conn = Connection(ws)
        task = asyncio.create_task(conn.request("write_attribute", {}))
        await asyncio.sleep(0)
        ws.push({"message_id": ws.sent[0]["message_id"], "error_code": 8, "details": "bad args"})
        with pytest.raises(MatterCommandError, match="bad args"):
            await task
        await conn.aclose()
    run(scenario())


def test_events_are_routed_and_stream_ends_on_close():
    async def scenario():
        ws = FakeWS()
        conn = Connection(ws)
        ws.push({"event": "attribute_updated", "data": [21, "1/513/0", 2100]})
        ws.push({"event": "attribute_updated", "data": [12, "1/69/0", False]})
        ws.close_stream()
        events = [e async for e in conn.events()]
        await conn.aclose()
        return events
    assert run(scenario()) == [AttributeUpdate(21, 1, 513, 0, 2100), SensorEvent(12, False)]


def test_pending_request_fails_when_connection_drops():
    async def scenario():
        ws = FakeWS()
        conn = Connection(ws)
        task = asyncio.create_task(conn.request("get_nodes"))
        await asyncio.sleep(0)
        ws.close_stream()
        with pytest.raises(NotConnectedError):
            await task
        await conn.aclose()
    run(scenario())


def frame(node, value):
    return {"event": "attribute_updated", "data": [node, "1/69/0", value]}


def test_a_bad_frame_is_logged_and_skipped_without_dropping_the_connection(monkeypatch, caplog):
    import matter_watchdog.client as client_module
    real = client_module.events_from_frame
    calls = {"n": 0}

    def flaky(data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("parser bug")
        return real(data)

    monkeypatch.setattr(client_module, "events_from_frame", flaky)

    async def scenario():
        ws = FakeWS()
        conn = Connection(ws)
        ws.push(frame(12, False))       # triggers the bug
        ws.push(frame(13, True))        # must still arrive
        ws.close_stream()
        events = [e async for e in conn.events()]
        await conn.aclose()
        return events

    with caplog.at_level("ERROR"):
        events = run(scenario())
    assert events == [SensorEvent(13, True)]
    assert "Error processing websocket frame" in caplog.text and "parser bug" in caplog.text


def test_unexpected_reader_failure_is_logged_and_ends_the_stream(caplog):
    async def scenario():
        ws = FakeWS()
        conn = Connection(ws)
        pending = asyncio.create_task(conn.request("get_nodes"))
        await asyncio.sleep(0)
        ws.fail_stream(RuntimeError("socket exploded"))
        with pytest.raises(NotConnectedError):          # waiting requests are released ...
            await pending
        events = [e async for e in conn.events()]       # ... and the event stream terminates
        await conn.aclose()
        return events

    with caplog.at_level("ERROR"):
        assert run(scenario()) == []
    assert "Websocket reader failed unexpectedly" in caplog.text and "socket exploded" in caplog.text
