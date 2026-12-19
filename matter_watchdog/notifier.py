"""Alert delivery. Swap in another implementation by satisfying `Notifier`."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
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


HttpPost = Callable[[str, bytes, dict[str, str], float], None]


def _http_post(url: str, data: bytes, headers: dict[str, str], timeout: float) -> None:
    """Blocking POST (run in a thread). Errors never mention the URL: it may contain a secret token."""
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(1024)
    except urllib.error.HTTPError as e:
        raise NotificationError(f"HTTP {e.code} {e.reason}") from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise NotificationError(f"request failed: {getattr(e, 'reason', e)!r}") from None


class NtfyNotifier:
    """Push notification through ntfy (https://ntfy.sh or a self-hosted server)."""

    def __init__(
        self, url: str, topic: str, *, token: str | None = None, priority: str | None = None,
        timeout: float = 15.0, post: HttpPost = _http_post,
    ) -> None:  # fmt: skip
        self._url, self._timeout, self._post = f"{url.rstrip('/')}/{topic}", timeout, post
        self._headers = {"Title": "matter-watchdog"}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        if priority:
            self._headers["Priority"] = priority

    async def send(self, payload: str) -> None:
        try:
            await asyncio.to_thread(self._post, self._url, payload.encode("utf-8"), self._headers, self._timeout)
        except NotificationError as e:
            raise NotificationError(f"ntfy: {e}") from None


class TelegramNotifier:
    def __init__(self, bot_token: str, chat_id: str, *, timeout: float = 15.0, post: HttpPost = _http_post) -> None:
        self._url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        self._chat_id, self._timeout, self._post = chat_id, timeout, post

    async def send(self, payload: str) -> None:
        body = json.dumps({"chat_id": self._chat_id, "text": payload}).encode("utf-8")
        try:
            await asyncio.to_thread(self._post, self._url, body, {"Content-Type": "application/json"}, self._timeout)
        except NotificationError as e:
            raise NotificationError(f"telegram: {e}") from None


class MultiNotifier:
    """Sends to every channel. Succeeds if at least one channel got the message; fails only if all failed."""

    def __init__(self, channels: Sequence[tuple[str, Notifier]]) -> None:
        self.channels = tuple(channels)

    async def send(self, payload: str) -> None:
        results = await asyncio.gather(*(c.send(payload) for _, c in self.channels), return_exceptions=True)
        failures = [(name, r) for (name, _), r in zip(self.channels, results, strict=True) if isinstance(r, Exception)]
        for name, error in failures:
            log.warning("Notification channel %s failed: %s", name, error)
        if failures and len(failures) == len(self.channels):
            raise NotificationError("; ".join(f"{name}: {error}" for name, error in failures))


class NotificationManager:
    """Policy in front of a notifier: the same message is not repeated within its cooldown, and a flood is
    capped at `max_per_hour` - what was held back is counted and mentioned in the next message."""

    def __init__(
        self,
        notifier: Notifier,
        *,
        now: Callable[[], datetime],
        cooldown_seconds: float = 60.0,
        max_per_hour: int = 30,
        record: Callable[[str, dict[str, object]], None] | None = None,
    ) -> None:
        self._notifier, self._now = notifier, now
        self._cooldown, self._max = cooldown_seconds, max_per_hour
        self._record = record or (lambda event, data: None)
        self._last: dict[str, datetime] = {}
        self._sent: deque[datetime] = deque()
        self._held_back = 0

    async def send(self, text: str, *, key: str | None = None, cooldown: float | None = None) -> bool:
        """True if the message went out, False if it was suppressed. Raises NotificationError if delivery failed."""
        now = self._now()
        key = key or text
        wait = self._cooldown if cooldown is None else cooldown
        last = self._last.get(key)
        if last is not None and now - last < timedelta(seconds=wait):
            self._record("notify-suppressed", {"why": "cooldown", "text": text})
            return False
        while self._sent and now - self._sent[0] >= timedelta(hours=1):
            self._sent.popleft()
        if len(self._sent) >= self._max:
            self._held_back += 1
            self._record("notify-suppressed", {"why": "rate limit", "text": text})
            log.warning("Notification suppressed (limit of %d per hour): %s", self._max, text)
            return False
        message = text
        if self._held_back:
            message += f"\n(+{self._held_back} further notification(s) were held back by the rate limit)"
        await self._notifier.send(message)
        self._held_back = 0
        self._sent.append(now)
        self._last[key] = now
        for old in [k for k, t in self._last.items() if now - t > timedelta(days=1)]:
            del self._last[old]
        self._record("notify", {"text": text})
        return True


__all__ = [
    "MultiNotifier",
    "NotificationError",
    "NotificationManager",
    "Notifier",
    "NtfyNotifier",
    "ScriptNotifier",
    "TcpBuzzerNotifier",
    "TelegramNotifier",
]
