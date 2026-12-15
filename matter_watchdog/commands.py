"""Helpers shared by everything that sends device commands (lights, plugs)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterable
from typing import Any

from .thermostat import CommandSender

ONOFF_CLUSTER = 0x0006


async def send_device_command(
    sender: CommandSender,
    node_id: int,
    endpoint: int,
    cluster: int,
    name: str,
    payload: dict[str, Any] | None = None,
) -> None:
    """A matterjs-server `device_command` (PascalCase command, camelCase payload fields)."""
    await sender.request(
        "device_command",
        {
            "node_id": node_id,
            "endpoint_id": endpoint,
            "cluster_id": cluster,
            "command_name": name,
            "payload": payload or {},
        },
    )


async def gather_all(operations: Iterable[Awaitable[None]]) -> None:
    """Run all operations concurrently. One failing device does not stop the others;
    after all have finished, the first error (if any) is raised."""
    results = await asyncio.gather(*operations, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
