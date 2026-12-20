"""Rule options live in the JSON config (`rules.settings.<rule>`), so changing a time or a temperature is a config
edit, not a code edit. The shape is the same for every per-device rule:

    "heating": {
      "default": { "schedule": [ { "at": "20:00", "setpoint": 5.5 } ], "window": { "delay": 20 } },
      "devices": { "21": { "window": { "sensors": [14] } },     # merged over the default: dicts merge,
                   "22": { "enabled": false } }                 # lists and numbers replace, null switches off
    }

A rule declares a schema (option -> validator) and gets checked, merged options back; a typo is an error with a hint.
A validator takes the raw value and returns it (converted), or raises ValueError("what was expected").
"""

from collections.abc import Callable, Mapping
from typing import Any

from .config import unknown_option
from .errors import SetupError

Validator = Callable[[Any], Any]


class Bad(ValueError):
    """A problem inside a nested object: `path` says where (window.sensors)."""

    def __init__(self, msg: str, path: tuple[str, ...] = ()) -> None:
        super().__init__(msg)
        self.msg, self.path = msg, path


def anything(v: Any) -> Any:
    return v


def number(v: Any) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"a number, got {v!r}")
    return v


def positive(v: Any) -> float:
    if number(v) <= 0:
        raise ValueError(f"a positive number, got {v!r}")
    return float(v)


def flag(v: Any) -> bool:
    if not isinstance(v, bool):
        raise ValueError(f"true or false, got {v!r}")
    return v


def ids(v: Any) -> list[int]:
    if not isinstance(v, list) or not v or not all(isinstance(i, int) and not isinstance(i, bool) for i in v):
        raise ValueError(f"a non-empty list of node ids, got {v!r}")
    return v


def one_of(*choices: Any) -> Validator:
    def check(v: Any) -> Any:
        if v not in choices:
            raise ValueError(f"one of {', '.join(map(repr, choices))}, got {v!r}")
        return v
    return check


def _check(values: Mapping[str, Any], schema: Mapping[str, Validator]) -> dict[str, Any]:
    for key in values:
        if key not in schema:
            raise Bad(unknown_option(key, schema))
    out: dict[str, Any] = {}
    for key, value in values.items():
        try:
            out[key] = None if value is None else schema[key](value)
        except Bad as e:
            raise Bad(e.msg, (key, *e.path)) from None
        except (ValueError, TypeError) as e:
            raise Bad(str(e), (key,)) from None
    return out


def obj(schema: Mapping[str, Validator], required: tuple[str, ...] = ()) -> Validator:
    """A nested object with its own schema."""

    def check(v: Any) -> dict[str, Any]:
        if not isinstance(v, Mapping):
            raise ValueError(f"an object, got {v!r}")
        out = _check(v, schema)
        for key in required:
            if out.get(key) is None:
                raise Bad("required", (key,))
        return out

    return check


def validate(values: Mapping[str, Any], schema: Mapping[str, Validator], where: str) -> dict[str, Any]:
    """Unknown options and bad values are a SetupError that names the option (`heating[48].window.delay: ...`)."""
    try:
        return _check(values, schema)
    except Bad as e:
        raise SetupError(f"{where}{''.join('.' + p for p in e.path)}: {e.msg}") from None


def merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """`over` on top of `base`: nested dicts merge, anything else (lists, numbers, null) replaces."""
    out = dict(base)
    for key, value in over.items():
        out[key] = merge(out[key], value) if isinstance(value, Mapping) and isinstance(out.get(key), Mapping) else value
    return out
