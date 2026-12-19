"""Python rules: the logic of the watchdog as plain Python files instead of JSON options.

A rule file defines `setup(w)` and registers handlers with decorators:

    def setup(w):
        window = w.sensor(12)
        heater = w.thermostat(21)

        @w.on_open(window)
        def opened(event):
            ...

See README ("Python rules") and rules/ for examples.
"""

from .api import Rules
from .arbiter import Arbiter
from .devices import LightHandle, PlugHandle, RuleError, SensorHandle, ThermostatHandle
from .engine import RuleEngine
from .gestures import Gesture, GestureDecoder
from .guard import Guard
from .ledger import WriteLedger
from .loader import RulesError, load_rules
from .model import TRANSIENT, Change, RuleState, retry
from .schedule import Effective, Schedule
from .scheduler import ScheduleRunner
from .settings import (
    check_keys,
    deep_merge,
    device_overrides,
    node_ids,
    positive,
    resolve_device,
)

__all__ = [
    "TRANSIENT",
    "Arbiter",
    "Change",
    "Effective",
    "Gesture",
    "GestureDecoder",
    "Guard",
    "LightHandle",
    "PlugHandle",
    "RuleEngine",
    "RuleError",
    "RuleState",
    "Rules",
    "RulesError",
    "Schedule",
    "ScheduleRunner",
    "SensorHandle",
    "ThermostatHandle",
    "WriteLedger",
    "check_keys",
    "deep_merge",
    "device_settings",
    "load_rules",
    "node_ids",
    "positive",
    "resolve_device",
    "retry",
]
