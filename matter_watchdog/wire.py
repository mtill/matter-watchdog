"""The matterjs-server websocket: frames in, `Event`s out, requests with answers.

Wire format (the python-matter-server contract, schema 11+):
  attribute_updated  {"event": "attribute_updated", "data": [node_id, "endpoint/cluster/attribute", value]}
  node_added/updated {"event": ..., "data": {"node_id", "available", "attributes": {"ep/cluster/attr": value}}}
  node_event         {"event": "node_event", "data": {"node_id", "endpoint_id", "cluster_id", "event_id", ...}}
  start_listening    answers with a list of nodes like the one above
A node that is unavailable has stale cached values: only its availability is reported.
"""

import asyncio
import itertools
import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import websockets

from .errors import LinkError

log = logging.getLogger("matter_watchdog")

SWITCH_CLUSTER = 0x003B
_PATH = re.compile(r"^(\d+)/(\d+)/(\d+)$")


@dataclass(frozen=True, slots=True)
class Attr:
    node: int
    ep: int
    cluster: int
    attr: int
    value: Any
    snapshot: bool = False  # from a full node dump (connect, node_updated), not a live report


@dataclass(frozen=True, slots=True)
class Avail:
    node: int
    available: bool


@dataclass(frozen=True, slots=True)
class Button:
    """A Generic Switch event. `event` is the cluster's event id, `count` the presses counted so far."""

    node: int
    ep: int
    event: int
    count: int | None = None
    number: int | None = None  # per node, increasing: lets us drop replays


Event = Attr | Avail | Button


def _int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def node_events(node: Any) -> Iterator[Event]:
    """Availability and (if reachable) every attribute of a node dump."""
    if not isinstance(node, dict) or not _int(node.get("node_id")):
        return
    nid = node["node_id"]
    if isinstance(available := node.get("available"), bool):
        yield Avail(nid, available)
        if not available:
            return
    attributes = node.get("attributes")
    for path, value in (attributes.items() if isinstance(attributes, dict) else ()):
        if isinstance(path, str) and (m := _PATH.match(path)):
            yield Attr(nid, *map(int, m.groups()), value, snapshot=True)


def frame_events(frame: dict[str, Any]) -> Iterator[Event]:
    name, data = frame.get("event"), frame.get("data")
    if name in ("node_added", "node_updated"):
        yield from node_events(data)
    elif name == "attribute_updated" and isinstance(data, list) and len(data) == 3:
        node, path, value = data
        if _int(node) and isinstance(path, str) and (m := _PATH.match(path)):
            yield Attr(node, *map(int, m.groups()), value)
    elif name == "node_event" and isinstance(data, dict) and data.get("cluster_id") == SWITCH_CLUSTER:
        node, ep, event, number = (data.get(k) for k in ("node_id", "endpoint_id", "event_id", "event_number"))
        if _int(node) and _int(ep) and _int(event):
            fields = data.get("data") if isinstance(data.get("data"), dict) else {}
            count = next((fields[k] for k in ("totalNumberOfPressesCounted", "currentNumberOfPressesCounted") if _int(fields.get(k))), None)
            yield Button(node, ep, event, count, number if _int(number) else None)


class Link:
    """One websocket to matterjs-server, kept alive by `run`. `request` works while it is connected."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.up = False
        self._ws: Any = None
        self._ids = itertools.count(1)
        self._pending: dict[str, tuple[asyncio.Future[Any], Callable[[Any], None] | None]] = {}

    async def request(self, command: str, args: dict[str, Any] | None = None, *, timeout: float = 15,
                      hook: Callable[[Any], None] | None = None) -> Any:
        """Send a command and wait for its answer. `hook(result)` runs inside the reader, before any later frame."""
        if self._ws is None:
            raise LinkError("not connected to matterjs-server")
        mid = str(next(self._ids))
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[mid] = (future, hook)
        try:
            await self._ws.send(json.dumps({"message_id": mid, "command": command, **({"args": args} if args is not None else {})}))
            return await asyncio.wait_for(future, timeout)
        except websockets.ConnectionClosed as e:
            raise LinkError("connection closed") from e
        finally:
            self._pending.pop(mid, None)

    async def run(self, emit: Callable[[Event], None], on_state: Callable[[bool], None]) -> None:
        """Connect, sync the state of all nodes, stream events; reconnect with backoff (1-30 s) forever.

        On every (re)connect the full state is emitted *before* `on_state(True)`."""
        delay = 1.0
        while True:
            try:
                log.info("Connecting to %s ...", self.url)
                async with websockets.connect(self.url, ping_interval=20, ping_timeout=20) as ws:
                    self._ws = ws
                    reader = asyncio.create_task(self._read(ws, emit))
                    try:
                        await self.request("start_listening", hook=lambda nodes: self._synced(nodes, emit, on_state))
                        delay = 1.0
                        await reader
                    finally:
                        reader.cancel()
            except (OSError, websockets.WebSocketException, TimeoutError, LinkError) as e:
                log.warning("Connection problem: %r", e)
            except Exception:
                log.exception("Unexpected error in the websocket client")
            finally:
                self._ws = None
                for future, _ in self._pending.values():
                    if not future.done():
                        future.set_exception(LinkError("connection closed"))
                if self.up:
                    self.up = False
                    on_state(False)
            log.info("Reconnecting in %g s ...", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    def _synced(self, nodes: Any, emit: Callable[[Event], None], on_state: Callable[[bool], None]) -> None:
        for node in nodes if isinstance(nodes, list) else ():
            for event in node_events(node):
                emit(event)
        self.up = True
        log.info("Connected and listening.")
        on_state(True)

    async def _read(self, ws: Any, emit: Callable[[Event], None]) -> None:
        async for raw in ws:
            try:
                frame = json.loads(raw)
                if not isinstance(frame, dict):
                    continue
                if (pending := self._pending.get(str(frame.get("message_id")))) is not None:
                    future, hook = pending
                    if future.done():
                        continue
                    if "error_code" in frame:
                        future.set_exception(LinkError(f"error {frame['error_code']}: {frame.get('details', '')}"))
                        continue
                    if hook:
                        hook(frame.get("result"))
                    future.set_result(frame.get("result"))
                else:
                    for event in frame_events(frame):
                        emit(event)
            except Exception:
                log.exception("Skipping a frame that could not be processed")
