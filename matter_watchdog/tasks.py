"""One background task per key: start (replacing), cancel, clean up after itself."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Hashable
from typing import Any, Generic, TypeVar

K = TypeVar("K", bound=Hashable)


class KeyedTasks(Generic[K]):
    """Used wherever "at most one running task per sensor/thermostat/outage" is needed."""

    def __init__(self) -> None:
        self._tasks: dict[K, asyncio.Task[None]] = {}

    def __contains__(self, key: object) -> bool:
        return key in self._tasks

    def start(self, key: K, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run `coro` under `key`; a task already running under that key is cancelled first."""
        self.cancel(key)
        task = asyncio.create_task(coro)
        self._tasks[key] = task

        def forget(finished: asyncio.Task[None]) -> None:
            if self._tasks.get(key) is finished:  # not if it was replaced meanwhile
                del self._tasks[key]

        task.add_done_callback(forget)
        return task

    def keys(self) -> list[K]:
        return list(self._tasks)

    def cancel(self, key: K) -> bool:
        """Cancel the task under `key`; True if there was one."""
        task = self._tasks.pop(key, None)
        if task is None:
            return False
        task.cancel()
        return True

    def cancel_all(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()

    async def aclose(self) -> None:
        tasks = list(self._tasks.values())
        self.cancel_all()
        await asyncio.gather(*tasks, return_exceptions=True)
