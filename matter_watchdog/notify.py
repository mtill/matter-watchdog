"""Outgoing messages: channels (mail script, ntfy, Telegram, TCP buzzer) and the policy in front of them.

A channel is anything with `async send(text)` that raises `NotifyError` on failure."""

import asyncio
import json
import logging
import os
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, Protocol

from .errors import NotifyError

log = logging.getLogger("matter_watchdog")


class Channel(Protocol):
    async def send(self, text: str) -> None: ...


class Buzzer:
    """A short-lived TCP connection that sends one newline-terminated ASCII payload."""

    def __init__(self, host: str, port: int, timeout: float = 15) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    async def send(self, text: str) -> None:
        async def deliver() -> None:
            _, writer = await asyncio.open_connection(self.host, self.port)
            try:
                writer.write(text.encode("ascii") + b"\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        try:
            await asyncio.wait_for(deliver(), self.timeout)
        except (OSError, TimeoutError) as e:
            raise NotifyError(f"buzzer {self.host}:{self.port}: {e!r}") from e


class Script:
    """`<command...> "<message>"`, run directly (never through a shell) so the message stays one argument."""

    def __init__(self, command: Sequence[str], timeout: float = 60) -> None:
        self.command, self.timeout = tuple(command), timeout

    async def send(self, text: str) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(*self.command, text, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            raise NotifyError(f"could not start {self.command[0]!r}: {e}") from e
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), self.timeout)
        except TimeoutError as e:
            raise NotifyError(f"{self.command[0]!r} timed out after {self.timeout:g}s") from e
        finally:
            if proc.returncode is None:  # timeout or cancellation: never leave it running
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise NotifyError(f"{self.command[0]!r} exited with {proc.returncode}: {stderr.decode(errors='replace').strip()[-300:] or 'no output'}")


class Http:
    """A POST; ntfy and Telegram differ only in URL, body and headers. Errors never mention the URL (it may hold a token)."""

    def __init__(self, name: str, url: str, body: Callable[[str], bytes], headers: dict[str, str], timeout: float = 15) -> None:
        self.name, self.url, self.body, self.headers, self.timeout = name, url, body, headers, timeout

    async def send(self, text: str) -> None:
        def post() -> None:
            request = urllib.request.Request(self.url, self.body(text), self.headers, method="POST")
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                response.read(1024)

        try:
            await asyncio.to_thread(post)
        except Exception as e:  # noqa: BLE001
            raise NotifyError(f"{self.name}: {getattr(e, 'reason', e)!r}") from None


def _secret(cfg: dict[str, Any], key: str) -> str | None:
    """`key` directly, or `key_env`: the name of an environment variable (unset: a warning and no channel)."""
    if cfg.get(key):
        return str(cfg[key])
    if env := cfg.get(f"{key}_env"):
        if not (value := os.environ.get(env)):
            log.warning("Environment variable %s is not set: that notification channel is off.", env)
        return value
    return None


def channels_from(alerts: dict[str, Any]) -> list[Channel]:
    """The channels of the config's `alerts` section."""
    found: list[Channel] = []
    if command := alerts.get("command"):
        found.append(Script(command, alerts.get("command_timeout_seconds", 60)))
    if (ntfy := alerts.get("ntfy")) is not None:
        headers = {"Title": "matter_watchdog", **({"Priority": ntfy["priority"]} if "priority" in ntfy else {})}
        if token := _secret(ntfy, "token"):
            headers["Authorization"] = f"Bearer {token}"
        found.append(Http("ntfy", f"{ntfy.get('url', 'https://ntfy.sh').rstrip('/')}/{ntfy['topic']}", str.encode, headers))
    if (tg := alerts.get("telegram")) is not None and (token := _secret(tg, "bot_token")):
        found.append(Http("telegram", f"https://api.telegram.org/bot{token}/sendMessage",
                          lambda t: json.dumps({"chat_id": tg["chat_id"], "text": t}).encode(), {"Content-Type": "application/json"}))
    return found


class Alerts:
    """All channels at once (sent if at least one got it), behind a policy: the same message is sent once per
    cooldown, and a flood is capped per hour - what was held back is counted in the next message."""

    def __init__(self, channels: Sequence[Channel], now: Callable[[], datetime] = datetime.now, *,
                 cooldown: float = 60, max_per_hour: int = 30, record: Callable[..., None] = lambda *a, **k: None) -> None:
        self.channels, self.now, self.cooldown, self.max_per_hour, self.record = channels, now, cooldown, max_per_hour, record
        self._last: dict[str, datetime] = {}
        self._sent: deque[datetime] = deque()
        self._held_back = 0

    async def send(self, text: str, key: str | None = None, cooldown: float | None = None) -> bool:
        """True if sent, False if suppressed by the policy. Raises NotifyError if every channel failed."""
        now, key = self.now(), key or text
        if (last := self._last.get(key)) and now - last < timedelta(seconds=self.cooldown if cooldown is None else cooldown):
            self.record("notify-suppressed", why="cooldown", text=text)
            return False
        while self._sent and now - self._sent[0] >= timedelta(hours=1):
            self._sent.popleft()
        if len(self._sent) >= self.max_per_hour:
            self._held_back += 1
            self.record("notify-suppressed", why="rate limit", text=text)
            log.warning("Notification suppressed (limit of %d per hour): %s", self.max_per_hour, text)
            return False
        if not self.channels:
            raise NotifyError("no notification channel is configured (config: alerts)")
        message = text + (f"\n(+{self._held_back} further notification(s) were held back by the rate limit)" if self._held_back else "")
        results = await asyncio.gather(*(c.send(message) for c in self.channels), return_exceptions=True)
        failures = [r for r in results if isinstance(r, Exception)]
        for failure in failures:
            log.warning("Notification channel failed: %s", failure)
        if len(failures) == len(self.channels):
            raise NotifyError("; ".join(map(str, failures)))
        self._held_back = 0
        self._sent.append(now)
        self._last = {k: t for k, t in self._last.items() if now - t < timedelta(days=1)} | {key: now}
        self.record("notify", text=text)
        return True
