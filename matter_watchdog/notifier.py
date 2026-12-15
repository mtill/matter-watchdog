"""Alert delivery. Swap in another implementation by satisfying `Notifier`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Protocol

log = logging.getLogger(__name__)


class NotificationError(RuntimeError):
    """Delivering a notification failed."""


class Notifier(Protocol):
    async def send(self, payload: str) -> None: ...


class TcpBuzzerNotifier:
    """Sends a newline-terminated ASCII payload over a short-lived TCP connection."""

    def __init__(self, host: str, port: int, timeout: float = 15.0) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout

    async def send(self, payload: str) -> None:
        try:
            await asyncio.wait_for(self._deliver(payload), self._timeout)
        except (OSError, TimeoutError) as e:
            raise NotificationError(
                f"TCP request to {self._host}:{self._port} failed: {e!r}"
            ) from e

    async def _deliver(self, payload: str) -> None:
        _, writer = await asyncio.open_connection(self._host, self._port)
        try:
            writer.write(payload.encode("ascii") + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


class ScriptNotifier:
    """Runs an external program with the message as its LAST argument.

        <command...> "<message>"

    The program is executed directly (no shell), so the message is always exactly one
    argument and can never be interpreted as shell syntax. A non-zero exit status, a
    missing program or a timeout is reported as NotificationError; a hung script is killed.
    """

    def __init__(self, command: Sequence[str], timeout: float = 60.0) -> None:
        self._command = tuple(command)
        self._timeout = timeout

    async def send(self, payload: str) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command,
                payload,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise NotificationError(f"could not start {self._command[0]!r}: {e}") from e

        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), self._timeout)
        except TimeoutError as e:
            raise NotificationError(f"{self._command[0]!r} timed out after {self._timeout:g}s") from e
        finally:
            if process.returncode is None:  # timeout or cancellation: never leave it running
                process.kill()
                await process.wait()

        if stdout.strip():
            log.debug("%s output: %s", self._command[0], stdout.decode(errors="replace").strip()[-300:])
        if process.returncode != 0:
            detail = stderr.decode(errors="replace").strip()[-300:] or "no error output"
            raise NotificationError(f"{self._command[0]!r} exited with status {process.returncode}: {detail}")
