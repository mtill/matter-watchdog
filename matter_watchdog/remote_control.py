"""Control lights and plugs with a remote (IKEA BILRESA): button events -> commands.

The remote does not talk to the devices. matterjs-server forwards its button events; this module
decodes them into gestures and commands the devices through LightService / PlugService.
(Direct Matter bindings from the remote to a bulb are reported to be unreliable.)

On/off/toggle act on lights and plugs alike; brightness, colour temperature and colour only on lights.

Scroll wheel (per direction endpoint)
    The first notch is an InitialPress, further notches arrive as MultiPressOngoing with a running
    count (roughly every 500 ms while spinning), and MultiPressComplete reports the total. Every
    notch is applied exactly once: each event applies the difference to the count seen so far.

Press button (single endpoint)
    MultiPressComplete carries the number of presses: 1 = single, 2 = double, 3 = triple. LongPress is
    the long press. Each gesture runs the configured action; a long press with a dimming action keeps
    dimming while the button is held (until LongRelease): by repeated steps, or - hold mode 'move' for
    brightness - by one Move command at the start and one Stop at the release.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Coroutine, Hashable
from typing import Any

from .config import Config
from .commands import gather_all
from .errors import MatterError
from .device_config import (
    DEFAULT_SCROLL_STEP_MIREDS,
    DEFAULT_SCROLL_STEP_PERCENT,
    HOLD_ACTIONS,
    ButtonBinding,
    WheelBinding,
)
from .lights import LightError, LightService
from .plugs import PlugError, PlugService
from .protocol import (
    INITIAL_PRESS,
    LONG_PRESS,
    LONG_RELEASE,
    MULTI_PRESS_COMPLETE,
    MULTI_PRESS_ONGOING,
    SWITCH_EVENT_NAMES,
    SwitchEvent,
)
from .tasks import KeyedTasks

log = logging.getLogger(__name__)

MAX_NOTCHES_PER_EVENT = 18  # the wheel's MultiPressMax
_PRESS_GESTURES = {1: "single", 2: "double", 3: "triple"}

_Key = tuple[int, int]  # (remote node id, endpoint)


class RemoteController:
    def __init__(
        self,
        config: Config,
        lights: LightService,
        plugs: PlugService,
        *,
        hold_repeat: float = 0.3,
        hold_timeout: float = 15.0,
    ) -> None:
        self._lights = lights
        self._plugs = plugs
        self._hold_repeat = hold_repeat
        self._hold_timeout = hold_timeout
        self._names = {r.node_id: r.label for r in config.remotes.values()}

        self._buttons: dict[_Key, ButtonBinding] = {}
        self._wheels: dict[_Key, tuple[WheelBinding, int]] = {}  # -> (binding, direction +1 up / -1 down)
        for remote in config.remotes.values():
            for button in remote.buttons:
                self._buttons[(remote.node_id, button.endpoint)] = button
            for wheel in remote.wheels:
                self._wheels[(remote.node_id, wheel.up_endpoint)] = (wheel, +1)
                self._wheels[(remote.node_id, wheel.down_endpoint)] = (wheel, -1)

        self._counted: dict[_Key, int] = {}  # notches already applied in the current scroll
        self._long_seen: set[_Key] = set()
        self._preset_index: dict[_Key, int] = {}
        self._last_number: dict[int, int] = {}
        self._tasks: KeyedTasks[Hashable] = KeyedTasks()
        self._ids = itertools.count()

    @property
    def enabled(self) -> bool:
        return bool(self._names)

    def handle_event(self, event: SwitchEvent) -> None:
        if event.node_id not in self._names or self._is_replay(event):
            return
        key = (event.node_id, event.endpoint)
        log.debug(
            "%s endpoint %d: %s count=%s",
            self._names[event.node_id],
            event.endpoint,
            SWITCH_EVENT_NAMES.get(event.event, event.event),
            event.count,
        )
        if (wheel := self._wheels.get(key)) is not None:
            self._on_wheel(wheel[0], wheel[1], key, event)
        elif (button := self._buttons.get(key)) is not None:
            self._on_button(button, key, event)

    async def aclose(self) -> None:
        await self._tasks.aclose()

    # -- decoding ---------------------------------------------------------------

    def _is_replay(self, event: SwitchEvent) -> bool:
        """A device numbers its events upwards; one seen before is a replay (e.g. after a reconnect)."""
        if event.number is None:
            return False
        last = self._last_number.get(event.node_id)
        if last is not None and event.number <= last:
            return True
        self._last_number[event.node_id] = event.number
        return False

    def _on_wheel(self, binding: WheelBinding, direction: int, key: _Key, event: SwitchEvent) -> None:
        counted = self._counted.get(key, 0)
        if event.event == INITIAL_PRESS:  # a new scroll starts: this is its first notch
            notches, self._counted[key] = 1, 1
        elif event.event == MULTI_PRESS_ONGOING and event.count is not None:
            notches = max(0, event.count - counted)
            self._counted[key] = max(counted, event.count)
        elif event.event == MULTI_PRESS_COMPLETE and event.count is not None:
            notches = max(0, event.count - counted)  # notches the ongoing events did not report
            self._counted[key] = 0
        else:
            return
        notches = min(notches, MAX_NOTCHES_PER_EVENT)
        if notches:
            self._spawn(
                f"scroll {'up' if direction > 0 else 'down'} x{notches}",
                self._scroll(binding, direction * notches),
            )

    def _on_button(self, binding: ButtonBinding, key: _Key, event: SwitchEvent) -> None:
        if event.event == INITIAL_PRESS:
            self._long_seen.discard(key)
        elif event.event == LONG_PRESS:
            self._long_seen.add(key)
            self._on_long_press(binding, key)
        elif event.event == LONG_RELEASE:
            self._tasks.cancel(("hold", *key))
        elif event.event == MULTI_PRESS_COMPLETE and event.count is not None:
            if key in self._long_seen:  # the long press was already handled
                self._long_seen.discard(key)
                return
            if gesture := _PRESS_GESTURES.get(event.count):
                self._run_action(binding, key, gesture)

    def _on_long_press(self, binding: ButtonBinding, key: _Key) -> None:
        action = binding.actions["long"]
        if action == "none":
            return
        if action in HOLD_ACTIONS:
            move = binding.hold_mode == "move" and action in ("brightness_up", "brightness_down")
            log.info(
                "%s endpoint %d: long press -> %s (while held, %s)",
                self._names[key[0]], key[1], action, "move" if move else "step",
            )  # fmt: skip
            hold = self._hold_move(binding, key, action) if move else self._hold(binding, key, action)
            self._tasks.start(("hold", *key), hold)
        else:
            self._run_action(binding, key, "long")

    def _run_action(self, binding: ButtonBinding, key: _Key, gesture: str) -> None:
        action = binding.actions[gesture]
        if action == "none":
            return
        self._spawn(f"{gesture} press -> {action}", self._perform(binding, key, action), key)

    # -- doing ----------------------------------------------------------------------

    def _spawn(self, what: str, coro: Coroutine[Any, Any, None], key: _Key | None = None) -> None:
        owner = self._names[key[0]] if key else "remote"
        self._tasks.start(("act", next(self._ids)), self._guard(f"{owner}: {what}", coro))

    @staticmethod
    async def _guard(what: str, coro: Coroutine[Any, Any, None]) -> None:
        """Failures are logged; they must never stop later gestures."""
        try:
            await coro
            log.info("%s", what)
        except (LightError, PlugError, MatterError, OSError) as e:
            log.error("%s failed: %s", what, e)
        except Exception:
            log.exception("%s failed unexpectedly", what)

    async def _scroll(self, binding: WheelBinding, steps: int) -> None:
        if binding.mode == "color_temperature":
            await gather_all(
                self._lights.step_color_temperature(i, steps, binding.step_mireds) for i in binding.lights
            )
        else:
            await gather_all(
                self._lights.step_brightness(i, steps, binding.step_percent) for i in binding.lights
            )

    async def _hold(self, binding: ButtonBinding, key: _Key, action: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._hold_timeout  # safety net if LongRelease never arrives
        while loop.time() < deadline:
            await self._guard(f"{self._names[key[0]]}: hold -> {action}", self._perform(binding, key, action))
            await asyncio.sleep(self._hold_repeat)

    async def _hold_move(self, binding: ButtonBinding, key: _Key, action: str) -> None:
        """Hold mode 'move': one Move command when the hold starts, one Stop when it ends.

        The task is cancelled on LongRelease (or by the safety timeout, if the release never arrives);
        either way the lights are stopped where they are.
        """
        owner = self._names[key[0]]
        up = action == "brightness_up"
        try:
            await self._guard(
                f"{owner}: hold -> {action} (start)",
                gather_all(self._lights.start_dimming(i, up, binding.hold_rate_percent) for i in binding.lights),
            )
            await asyncio.sleep(self._hold_timeout)
        finally:
            await self._guard(
                f"{owner}: hold -> {action} (stop)",
                gather_all(self._lights.stop_dimming(i) for i in binding.lights),
            )

    def _is_on(self, binding: ButtonBinding) -> bool | None:
        """Whether the controlled devices count as on: any known-on device makes the group on.
        None if the state of none of them is known."""
        states = [self._lights.is_on(i) for i in binding.lights] + [
            self._plugs.is_on(i) for i in binding.plugs
        ]
        known = [state for state in states if state is not None]
        return any(known) if known else None

    async def _switch(self, binding: ButtonBinding, action: str) -> None:
        """on / off / toggle, for lights and plugs together."""
        light, plug = {
            "on": (self._lights.on, self._plugs.on),
            "off": (self._lights.off, self._plugs.off),
            "toggle": (self._lights.toggle, self._plugs.toggle),
        }[action]
        await gather_all([light(i) for i in binding.lights] + [plug(i) for i in binding.plugs])

    async def _perform(self, binding: ButtonBinding, key: _Key, action: str) -> None:
        if action == "toggle":
            # Toggling each device alone would leave a mixed group mixed: decide for the whole group.
            group_is_on = self._is_on(binding)
            await self._switch(binding, "toggle" if group_is_on is None else "off" if group_is_on else "on")
        elif action in ("on", "off"):
            await self._switch(binding, action)
        elif action in ("next_color", "previous_color"):
            await self._cycle_color(binding, key, forward=action == "next_color")
        elif action == "reset":
            await gather_all(self._lights.reset(i) for i in binding.lights)
        else:
            await self._dim(binding, action)

    async def _dim(self, binding: ButtonBinding, action: str) -> None:
        """brightness_up / brightness_down / cooler / warmer: one step, lights only."""
        service = self._lights
        if action in ("brightness_up", "brightness_down"):
            steps = 1 if action == "brightness_up" else -1
            await gather_all(
                service.step_brightness(i, steps, DEFAULT_SCROLL_STEP_PERCENT) for i in binding.lights
            )
        else:
            steps = 1 if action == "cooler" else -1
            await gather_all(
                service.step_color_temperature(i, steps, DEFAULT_SCROLL_STEP_MIREDS) for i in binding.lights
            )

    async def _cycle_color(self, binding: ButtonBinding, key: _Key, *, forward: bool) -> None:
        presets = binding.presets
        current = self._preset_index.get(key)
        if current is None:
            index = 0 if forward else len(presets) - 1
        else:
            index = (current + (1 if forward else -1)) % len(presets)
        self._preset_index[key] = index
        await gather_all(self._lights.apply_preset(i, presets[index]) for i in binding.lights)
