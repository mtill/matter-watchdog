"""Websocket access to matterjs-server.

* `Connection`   - one websocket session: request/response + pushed events.
* `connect()`    - async context manager producing a Connection (used by one-shot CLI commands).
* `MatterClient` - long-lived supervisor: reconnects with backoff, re-syncs state
                   from the `start_listening` snapshot, and offers `request()`.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import websockets

from .errors import MatterError
from .protocol import (
    Event,
    build_request,
    decode,
    events_from_frame,
    events_from_snapshot,
)

log = logging.getLogger(__name__)

_CLOSED = object()


class NotConnectedError(MatterError):
    """No (or a lost) connection to matterjs-server."""


class MatterCommandError(MatterError):
    """matterjs-server answered a command with an error."""


class Connection:
    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._queue: asyncio.Queue[object] = asyncio.Queue()
        # Optional tap on every pushed (non-response) frame, decoded but before it is interpreted.
        self.on_pushed_frame: Callable[[dict[str, Any]], None] | None = None
        self._reader = asyncio.create_task(self._read_loop(), name="matter-reader")

    async def request(
        self, command: str, args: dict[str, Any] | None = None, *, timeout: float = 15.0
    ) -> Any:
        message_id = str(next(self._ids))
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        try:
            try:
                await self._ws.send(build_request(message_id, command, args))
            except websockets.ConnectionClosed as e:
                raise NotConnectedError("connection closed") from e
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(message_id, None)

    async def events(self) -> AsyncIterator[Event]:
        """Pushed events; ends when the connection closes."""
        while True:
            item = await self._queue.get()
            if item is _CLOSED:
                self._queue.put_nowait(_CLOSED)  # keep it terminal for repeated calls
                return
            yield item  # type: ignore[misc]

    async def aclose(self) -> None:
        self._reader.cancel()
        await asyncio.gather(self._reader, return_exceptions=True)

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    self._handle_frame(raw)
                except Exception:
                    # One malformed/unexpected frame must not take the connection down.
                    log.exception("Error processing websocket frame; skipping it.")
        except websockets.WebSocketException as e:
            log.warning("Connection dropped (%r).", e)
        except Exception:
            # Never let the reader die silently: log it; the supervisor then reconnects.
            log.exception("Websocket reader failed unexpectedly.")
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(NotConnectedError("connection closed"))
            self._queue.put_nowait(_CLOSED)

    def _handle_frame(self, raw: str | bytes) -> None:
        data = decode(raw)
        if data is None:
            return
        future = self._pending.get(str(data.get("message_id")))
        if future is not None:
            if not future.done():
                if "error_code" in data:
                    future.set_exception(
                        MatterCommandError(f"error {data['error_code']}: {data.get('details', '')}")
                    )
                else:
                    future.set_result(data.get("result"))
            return
        if self.on_pushed_frame is not None:
            try:
                self.on_pushed_frame(data)
            except Exception:
                log.exception("Pushed-frame tap failed.")
        for event in events_from_frame(data):
            self._queue.put_nowait(event)


@asynccontextmanager
async def connect(
    url: str, *, ping_interval: float = 20, ping_timeout: float = 20
) -> AsyncIterator[Connection]:
    async with websockets.connect(
        url, ping_interval=ping_interval, ping_timeout=ping_timeout
    ) as ws:
        connection = Connection(ws)
        try:
            yield connection
        finally:
            await connection.aclose()


class MatterClient:
    def __init__(
        self,
        url: str,
        *,
        backoff_initial: float = 1,
        backoff_max: float = 30,
        on_connection_change: Callable[[bool], None] | None = None,
    ) -> None:
        self._url = url
        self.on_connection_change = on_connection_change  # may be set after construction
        self._connected = False
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._connection: Connection | None = None

    def _set_connected(self, connected: bool) -> None:
        """Report up/down transitions (not repeats) to the optional callback."""
        if connected == self._connected:
            return
        self._connected = connected
        if self.on_connection_change is not None:
            try:
                self.on_connection_change(connected)
            except Exception:
                log.exception("Connection-change callback failed.")

    async def request(self, command: str, args: dict[str, Any] | None = None) -> Any:
        if self._connection is None:
            raise NotConnectedError("not connected to matterjs-server")
        return await self._connection.request(command, args)

    async def events(self) -> AsyncIterator[Event]:
        """Yield events forever, reconnecting with exponential backoff.

        After every (re)connect the current state of all nodes is yielded first
        (flagged `snapshot=True` for sensors), so nothing missed while offline is lost.
        """
        backoff = self._backoff_initial
        while True:
            try:
                log.info("Connecting to matterjs-server at %s...", self._url)
                async with connect(self._url) as connection:
                    snapshot = await connection.request("start_listening")
                    log.info("Connected and listening.")
                    self._connection = connection
                    self._set_connected(True)
                    backoff = self._backoff_initial
                    for event in events_from_snapshot(snapshot):
                        yield event
                    async for event in connection.events():
                        yield event
                log.warning("Connection closed.")
            except (
                websockets.WebSocketException,
                OSError,
                TimeoutError,
                NotConnectedError,
                MatterCommandError,
            ) as e:
                log.warning("Connection problem (%r).", e)
            except Exception:
                log.exception("Unexpected error in websocket client.")
            finally:
                self._connection = None
                self._set_connected(False)

            log.info("Reconnecting in %g seconds...", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._backoff_max)
