"""Background tasks that never die silently: failures are logged and nothing else is affected."""

import asyncio
import inspect
import logging
from collections.abc import Callable, Coroutine, Hashable
from typing import Any

from .errors import MatterError

log = logging.getLogger("matter_watchdog")


def log_failure(label: str, error: BaseException) -> None:
    """Expected failures (device unreachable, ...) are one line; bugs get a traceback."""
    if isinstance(error, (MatterError, OSError)):
        log.error("%s failed: %s", label, error)
    else:
        log.error("%s failed unexpectedly", label, exc_info=error)


async def guarded(label: str, coro: Coroutine[Any, Any, Any]) -> None:
    try:
        await coro
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - this is the isolation boundary
        log_failure(label, e)


def takes_positional(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL) for p in params)


def isolate(label: str, fn: Callable[..., Any], spawn: Callable[[Coroutine[Any, Any, Any], str], Any]) -> Callable[..., None]:
    """`fn` as a function that never raises. A coroutine function becomes a task (via `spawn`), so a slow
    handler never blocks the event that triggered it. A handler without parameters is called without the event."""
    wants_event = takes_positional(fn)

    def call(*args: Any) -> None:
        try:
            result = fn(*args) if wants_event else fn()
            if asyncio.iscoroutine(result):
                spawn(result, label)
        except Exception as e:  # noqa: BLE001
            log_failure(label, e)

    return call


class Tasks:
    """Keyed tasks (starting one with a key that is running replaces it) plus anonymous ones."""

    def __init__(self) -> None:
        self._keyed: dict[Hashable, asyncio.Task[None]] = {}
        self._loose: set[asyncio.Task[None]] = set()

    def start(self, coro: Coroutine[Any, Any, Any], key: Hashable = None, label: str = "task") -> asyncio.Task[None]:
        if key is not None:
            self.cancel(key)
        task = asyncio.create_task(guarded(f"{label} {key}" if key is not None else label, coro))
        task.add_done_callback(lambda t: coro.close() if t.cancelled() else None)  # cancelled before its first step
        if key is None:
            self._loose.add(task)
            task.add_done_callback(self._loose.discard)
        else:
            self._keyed[key] = task
            task.add_done_callback(lambda t: self._keyed.pop(key) if self._keyed.get(key) is t else None)
        return task

    def cancel(self, key: Hashable) -> bool:
        task = self._keyed.pop(key, None)
        if task is not None:
            task.cancel()
        return task is not None

    def running(self, key: Hashable) -> bool:
        return key in self._keyed

    def cancel_all(self) -> None:
        for task in [*self._keyed.values(), *self._loose]:
            task.cancel()
        self._keyed.clear()

    async def aclose(self) -> None:
        tasks = [*self._keyed.values(), *self._loose]
        self.cancel_all()
        await asyncio.gather(*tasks, return_exceptions=True)
