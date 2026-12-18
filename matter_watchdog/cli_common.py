"""Helpers shared by the CLI command modules."""

from __future__ import annotations

from typing import Protocol, TypeVar

from .client import Connection
from .protocol import AttributeUpdate, NodeAvailability, events_from_snapshot


class _Tracker(Protocol):
    def handle_event(self, update: AttributeUpdate) -> None: ...


T = TypeVar("T", bound=_Tracker)


async def load_tracker(tracker: T, connection: Connection) -> tuple[T, set[int]]:
    """Feed the server's current state into `tracker`; also returns the ids of offline nodes."""
    offline: set[int] = set()
    for event in events_from_snapshot(await connection.request("get_nodes")):
        if isinstance(event, AttributeUpdate):
            tracker.handle_event(event)
        elif isinstance(event, NodeAvailability) and not event.available:
            offline.add(event.node_id)
    return tracker, offline
