"""Layered settings for rules: a `default` that every device inherits, plus per-device overrides.

Rules read their options from the JSON config (`rules.settings.<rule>`), so that changing a time or a
temperature is a config edit, not a code edit. The shape is the same for every rule:

    "heating": {
      "default": { "schedule": [ { "at": "20:00", "setpoint": 5.5 } ], "window": { "delay": 20 } },
      "devices": { "21": { "window": { "sensors": [14] } },     # merged over the default (dicts are merged,
                   "22": { "enabled": false } }                 # everything else - lists, numbers - replaces)
    }

A `null` value switches an inherited option off for that device (`"window": null`).
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import Rules

DEFAULT = "default"
DEVICES = "devices"


def check_keys(values: Mapping[str, Any], allowed: Iterable[str], where: str) -> None:
    """Unknown keys are an error (with a "did you mean" hint), like in the JSON config."""
    allowed = tuple(allowed)
    for key in values:
        if key not in allowed:
            hint = difflib.get_close_matches(str(key), allowed, n=1)
            tip = f" Did you mean {hint[0]!r}?" if hint else f" Allowed: {', '.join(allowed)}."
            raise ValueError(f"{where}: unknown option {key!r}.{tip}")


def deep_merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """`over` on top of `base`: nested dicts are merged, anything else is replaced."""
    merged = dict(base)
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def device_overrides(section: Mapping[str, Any], where: str) -> dict[int, Mapping[str, Any]]:
    """The `devices` object of a settings section: node id -> its options."""
    check_keys(section, (DEFAULT, DEVICES), where)
    raw = section.get(DEVICES) or {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}.{DEVICES}: expected an object of node id -> options.")
    result: dict[int, Mapping[str, Any]] = {}
    for key, options in raw.items():
        try:
            node_id = int(key)
        except (TypeError, ValueError):
            raise ValueError(f"{where}.{DEVICES}: {key!r} is not a node id.") from None
        if not isinstance(options, Mapping):
            raise ValueError(f"{where}.{DEVICES}.{key}: expected an object.")
        result[node_id] = options
    return result


def resolve_device(section: Mapping[str, Any], node_id: int, *, allowed: Iterable[str], where: str) -> dict[str, Any]:
    """Options of one device: the section's `default`, overridden by `devices.<node_id>`.

    Every option name is checked against `allowed` (top level only; nested objects are the rule's business).
    """
    default = section.get(DEFAULT) or {}
    if not isinstance(default, Mapping):
        raise ValueError(f"{where}.{DEFAULT}: expected an object.")
    own = device_overrides(section, where).get(node_id, {})
    allowed = tuple(allowed)
    check_keys(default, allowed, f"{where}.{DEFAULT}")
    check_keys(own, allowed, f"{where}.{DEVICES}.{node_id}")
    return deep_merge(default, own)


def node_ids(value: Any, where: str) -> list[int]:
    """A non-empty list of node ids (what an option like `sensors` holds)."""
    if not isinstance(value, list) or not value or not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
        raise ValueError(f"{where}: give a non-empty list of node ids, got {value!r}.")
    return value


def positive(value: Any, where: str) -> float:
    """A number greater than zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{where}: a positive number, got {value!r}.")
    return float(value)


def device_settings(
    w: Rules,
    rule: str,
    options: Iterable[str],
    *,
    kind: str,
    listed_only: bool = False,
    section: Mapping[str, Any] | None = None,
) -> Iterator[tuple[int, dict[str, Any]]]:
    """The devices a rule handles with their resolved options: `for node_id, cfg in w.device_settings(...)`.

    Reads `rules.settings.<rule>` (or the given `section`): every configured device of `kind` gets the
    `default` options with its own `devices.<node_id>` entry on top; with `listed_only` only the devices
    that have such an entry (for rules most devices have nothing to do with). Devices with
    `"enabled": false` are skipped. Unknown options and unknown node ids are errors with a hint;
    a rule without settings logs a warning and handles nothing.
    """
    if section is None:
        section = w.settings.get(rule)
        if section is None:
            w.log.warning("No rules.settings.%s in the config: this rule does nothing.", rule)
            return
    inventory = w.inventory(kind)
    listed = device_overrides(section, rule)
    for node_id in listed:
        if node_id not in inventory:
            raise ValueError(f"{rule}.{DEVICES}: node {node_id} is not in the config's '{kind}s'.")
    for node_id in listed if listed_only else inventory:
        cfg = resolve_device(section, node_id, allowed=(*options, "enabled"), where=rule)
        if cfg.get("enabled", True):
            yield node_id, cfg
