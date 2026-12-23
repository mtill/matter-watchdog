"""REST API (config: `api`). Every request needs `Authorization: Bearer <token>`.

    GET /api/lights                               all lights and their state
    GET /api/lights/<light>                       one light
    PUT /api/lights/<light>/power                 {"on": true}
    PUT /api/lights/<light>/brightness            {"percent": 40}
    PUT /api/lights/<light>/color                 {"rgb": "#ff8800"}
    PUT /api/lights/<light>/color-temperature     {"kelvin": 2700}
    GET /api/mode                                 the house mode and the available ones
    PUT /api/mode                                 {"mode": "away"}

<light> is the light's id from the config (or its node id). Paths follow /api/<device type>/<device>/<property>: GET
reads, PUT sets. To add an endpoint, write its method and add one line to `ROUTES`.
The HTTP server runs in its own threads; everything that touches the hub runs on the daemon's event loop.
"""

import asyncio
import hmac
import json
import logging
import re
import threading
from collections.abc import Callable, Coroutine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit

from .config import set_active_mode
from .errors import TRANSIENT, DeviceError, SetupError
from .hub import Hub
from .rules import RuleSet

log = logging.getLogger("matter_watchdog.api")
MAX_BODY = 4096
TIMEOUT = 30  # seconds for all device commands of one request


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def field(data: Any, name: str) -> Any:
    """The value of a request body that must be exactly `{"<name>": value}`."""
    if not isinstance(data, dict) or set(data) != {name}:
        raise ApiError(400, f'the body must be a JSON object with exactly one key: "{name}"')
    return data[name]


def parse_power(data: Any) -> bool:
    if not isinstance(on := field(data, "on"), bool):
        raise ApiError(400, '"on" must be true or false')
    return on


def parse_brightness(data: Any) -> float:
    if not (_number(percent := field(data, "percent")) and 1 <= percent <= 100):
        raise ApiError(400, '"percent" must be a number from 1 to 100')
    return percent


def parse_color(data: Any) -> str:
    rgb = field(data, "rgb")
    if not (isinstance(rgb, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", rgb)) or rgb == "#000000":
        raise ApiError(400, '"rgb" must look like "#ff8800" (and not be black: to switch off, use .../power)')
    return rgb


def parse_color_temperature(data: Any) -> float:
    if not (_number(kelvin := field(data, "kelvin")) and 1000 <= kelvin <= 20000):
        raise ApiError(400, '"kelvin" must be a number from 1000 to 20000')
    return kelvin


class Lights:
    """What the requests do. All methods run on the event loop."""

    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self._locks: dict[int, asyncio.Lock] = {}

    def _find(self, key: str) -> Any:
        nodes = self.hub.cfg.of_kind("light")
        for node in nodes:
            if key in (self.hub.cfg.devices[node].id, str(node)):
                return self.hub.devices[node]
        ids = ", ".join(self.hub.cfg.devices[n].id for n in nodes) or "none"
        raise ApiError(404, f"no light {key!r} (configured: {ids})")

    def _state(self, light: Any) -> dict[str, Any]:
        return {"id": self.hub.cfg.devices[light.node].id, "name": light.name, "node_id": light.node, "online": self.hub.available.get(light.node),
                "on": light.is_on, "brightness": light.brightness, "kelvin": light.kelvin}

    async def list(self) -> dict[str, Any]:
        return {"lights": [self._state(self._find(str(n))) for n in self.hub.cfg.of_kind("light")]}

    async def get(self, key: str) -> dict[str, Any]:
        return self._state(self._find(key))

    async def set_power(self, key: str, body: Any) -> dict[str, Any]:
        on = parse_power(body)
        return await self._send(key, body, lambda light: light.turn_on() if on else light.turn_off())

    async def set_brightness(self, key: str, body: Any) -> dict[str, Any]:
        percent = parse_brightness(body)
        return await self._send(key, body, lambda light: light.set_brightness(percent))

    async def set_color(self, key: str, body: Any) -> dict[str, Any]:
        rgb = parse_color(body)
        return await self._send(key, body, lambda light: light.set_rgb(rgb))

    async def set_color_temperature(self, key: str, body: Any) -> dict[str, Any]:
        kelvin = parse_color_temperature(body)
        return await self._send(key, body, lambda light: light.set_kelvin(kelvin))

    async def _send(self, key: str, body: dict[str, Any],
                    command: Callable[[Any], Coroutine[Any, Any, None]]) -> dict[str, Any]:
        light = self._find(key)
        if self.hub.connected is not True:
            raise ApiError(503, "not connected to matterjs-server")
        async with self._locks.setdefault(light.node, asyncio.Lock()):  # one request at a time per light
            await command(light)
        self.hub.history.record("api", device=light.name, node=light.node, request=body)
        answer: dict[str, Any] = {"ok": True, "id": self.hub.cfg.devices[light.node].id, "sent": body}
        arbiter = self.hub.arbiters.get(light.node)
        if arbiter and any(o["enforce"] for o in arbiter.status()["overrides"]):
            answer["warning"] = "a rule (e.g. the active house mode) controls this light and may undo the change"
        return answer


class Modes:
    """The house mode (rules/modes.py). All methods run on the event loop; none of them awaits, so two requests never
    interleave."""

    def __init__(self, hub: Hub, rules: RuleSet, reload: Callable[[], None]) -> None:
        self.hub, self.rules, self.reload = hub, rules, reload

    async def get(self) -> dict[str, Any]:
        if "active" not in (report := self.rules.reports().get("modes", {})):
            raise ApiError(404, "modes are not set up (rules/modes.py and rule_settings.modes)")
        return report

    async def put(self, body: Any) -> dict[str, Any]:
        name = field(body, "mode")
        before = await self.get()
        if name not in before["available"]:
            raise ApiError(400, f'"mode" must be one of: {", ".join(before["available"])}')
        if name != before["selected"]:  # a reload puts mode values back over manual changes: not for a no-op
            self._switch(name)
            self.hub.history.record("api", request=body)
        now = await self.get()
        answer: dict[str, Any] = {"ok": True, **now}
        if now["active"] != name:
            answer["warning"] = f"the calendar keeps {now['active']!r} active; {name!r} applies when that period ends"
        elif self.hub.connected is not True:
            answer["warning"] = "saved; not connected to matterjs-server, the devices follow once it is back"
        return answer

    def _switch(self, name: str) -> None:
        """Save to the config (as `matter_watchdog mode` does) and reload; a config that does not load is put back."""
        try:
            restore = set_active_mode(self.hub.cfg.path, name)
            try:
                self.reload()
                if (self.rules.reports().get("modes") or {}).get("selected") != name:
                    raise SetupError("the reloaded config did not take the new mode")
            except Exception:
                restore()
                raise
        except SetupError as e:
            log.error("Cannot switch to mode %s: %s", name, e)
            raise ApiError(409, f"mode not changed: {e}") from None
        except OSError as e:
            log.error("Cannot switch to mode %s: %s", name, e)
            raise ApiError(500, "mode not changed: cannot read or write the config file") from None


# (method, path, method of `Lights` or `Modes`). A {part} of the path is passed as an argument; PUT also passes the body.
ROUTES = (
    ("GET", "/api/lights", Lights.list),
    ("GET", "/api/lights/{light}", Lights.get),
    ("PUT", "/api/lights/{light}/power", Lights.set_power),
    ("PUT", "/api/lights/{light}/brightness", Lights.set_brightness),
    ("PUT", "/api/lights/{light}/color", Lights.set_color),
    ("PUT", "/api/lights/{light}/color-temperature", Lights.set_color_temperature),
    ("GET", "/api/mode", Modes.get),
    ("PUT", "/api/mode", Modes.put),
)


def find_route(method: str, path: str) -> tuple[Callable[..., Any], list[str]]:
    allowed = []
    for verb, pattern, action in ROUTES:
        if match := re.fullmatch(re.sub(r"\{\w+\}", "([^/]+)", pattern), path):
            if verb == method:
                return action, [unquote(part) for part in match.groups()]
            allowed.append(verb)
    if allowed:
        raise ApiError(405, f"use {' or '.join(allowed)} for this path")
    raise ApiError(404, "not found")


class Handler(BaseHTTPRequestHandler):
    timeout = 10  # a client that stops sending must not keep a thread forever
    token: bytes
    lights: Lights
    modes: Modes
    loop: asyncio.AbstractEventLoop

    def do_GET(self) -> None:
        self._handle("GET")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def _handle(self, method: str) -> None:
        try:
            status, payload = 200, self._route(method)
        except ApiError as e:
            status, payload = e.status, {"error": str(e)}
        except DeviceError as e:
            status, payload = 400, {"error": str(e)}
        except TimeoutError:
            status, payload = 504, {"error": "the light did not answer in time"}
        except TRANSIENT as e:
            status, payload = 502, {"error": str(e)}
        except Exception:
            log.exception("Request failed")
            status, payload = 500, {"error": "internal error"}
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        self.wfile.write(body)

    def _route(self, method: str) -> dict[str, Any]:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        # compare_digest: the time it takes does not reveal how much of a guess was right
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), self.token):
            raise ApiError(401, "missing or wrong token")
        action, args = find_route(method, urlsplit(self.path).path)
        if method == "PUT":
            args.append(self._body())
        target = self.modes if action in vars(Modes).values() else self.lights
        return self._run(action(target, *args))

    def _body(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiError(411, "Content-Length required") from None
        if not 0 <= length <= MAX_BODY:
            raise ApiError(413, f"body must be at most {MAX_BODY} bytes")
        try:
            return json.loads(self.rfile.read(length))
        except ValueError:
            raise ApiError(400, "body is not valid JSON") from None

    def _run(self, work: Coroutine[Any, Any, dict[str, Any]]) -> dict[str, Any]:
        future = asyncio.run_coroutine_threadsafe(work, self.loop)
        try:
            return future.result(TIMEOUT)
        except TimeoutError:
            future.cancel()
            raise

    def log_message(self, format: str, *args: object) -> None:
        log.debug("%s - %s", self.address_string(), format % args)


def serve(hub: Hub, loop: asyncio.AbstractEventLoop, token: str, host: str = "0.0.0.0", port: int = 6142, *,
          rules: RuleSet, reload: Callable[[], None]) -> ThreadingHTTPServer:
    """Start serving in a background thread; stop with `.shutdown()` and `.server_close()`."""
    handler = type("ApiHandler", (Handler,), {
        "token": token.encode(), "lights": Lights(hub), "modes": Modes(hub, rules, reload), "loop": loop})
    server = ThreadingHTTPServer((host, port), handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="api").start()
    return server
