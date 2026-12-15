"""Shared test helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from matter_watchdog.protocol import Event, decode, events_from_frame


def parse_frame(message: str | bytes) -> list[Event]:
    """Decode a raw websocket text frame into events (what the client does for pushed frames)."""
    data = decode(message)
    return events_from_frame(data) if data is not None else []


async def eventually(
    condition: Callable[[], object], timeout: float = 3.0, interval: float = 0.01
) -> None:
    """Wait until `condition()` is truthy - fails the test after `timeout` instead of sleeping blindly."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"condition not met within {timeout}s")
        await asyncio.sleep(interval)
