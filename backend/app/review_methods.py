"""The per-project `review_methods` setting: defaults, merge, shape validation
of a patch (`validate`), validation of the merged result before it is stored
(`validate_merged`, the place for cross-field rules) and the loosening rule.
"""

from __future__ import annotations

import json

from .models import Project

DEFAULTS = {
    "move_check": {"enabled": True, "min_block_lines": 3},
    "static": {"enabled": False},
    # min_confidence 60 is vulture's confidence for an unused function
    "complexity": {"enabled": False, "max_cc_growth": 5, "min_confidence": 60},
    "security": {"enabled": False, "min_severity": "medium"},
    "mutation": {"enabled": False, "min": 2, "max": 10, "lines_per_mutation": 25},
    "diff_coverage": {"enabled": False, "min_percent": 80},
}
SEVERITIES = ("low", "medium", "high")


def _check_field(method: str, name: str, value: object) -> None:
    """ValueError when `value` is not valid for the field `name` of `method`."""
    if name not in DEFAULTS[method]:
        raise ValueError(f"unknown field review_methods.{method}.{name}")
    if name == "enabled" and not isinstance(value, bool):
        raise ValueError(f"review_methods.{method}.enabled must be a bool")
    if name == "min_block_lines" and (
        isinstance(value, bool) or not isinstance(value, int) or value < 1
    ):
        raise ValueError(f"review_methods.{method}.min_block_lines must be an int >= 1")
    if name in ("min", "max", "lines_per_mutation") and (
        isinstance(value, bool) or not isinstance(value, int) or value < 1
    ):
        raise ValueError(f"review_methods.{method}.{name} must be an int >= 1")
    if name == "max_cc_growth" and (
        isinstance(value, bool) or not isinstance(value, int) or value < 0
    ):
        raise ValueError(f"review_methods.{method}.max_cc_growth must be an int >= 0")
    if name == "min_confidence" and (
        isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100
    ):
        raise ValueError(f"review_methods.{method}.min_confidence must be an int from 0 to 100")
    if name == "min_severity" and value not in SEVERITIES:
        raise ValueError(f"review_methods.{method}.min_severity must be one of low|medium|high")
    if name == "min_percent" and (
        isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100
    ):
        raise ValueError(f"review_methods.{method}.min_percent must be a number from 0 to 100")


def _accepted(method: str, name: str, value: object) -> bool:
    try:
        _check_field(method, name, value)
    except ValueError:
        return False
    return True


def effective(project: Project | None) -> dict:
    """The project's review methods: the stored values over the defaults
    (NULL, or no project, = the defaults). A stored field that fails its
    per-field rule is dropped silently: its default is used."""
    try:
        stored = json.loads((project.review_methods if project is not None else None) or "{}")
    except (TypeError, ValueError):
        stored = {}
    out = {method: dict(values) for method, values in DEFAULTS.items()}
    if isinstance(stored, dict):
        for method, values in stored.items():
            if method in out and isinstance(values, dict):
                out[method].update(
                    {k: v for k, v in values.items() if _accepted(method, k, v)}
                )
    return out


def validate(patch: dict) -> dict:
    """The patch when its shape is valid; ValueError otherwise."""
    if not isinstance(patch, dict):
        raise ValueError("review_methods must be an object")
    for method, values in patch.items():
        if method not in DEFAULTS:
            raise ValueError(f"unknown review method {method!r}")
        if not isinstance(values, dict):
            raise ValueError(f"review_methods.{method} must be an object")
        for name, value in values.items():
            _check_field(method, name, value)
    return patch


def validate_merged(methods: dict) -> dict:
    """The merged per-method dict (the stored values with a patch over them)
    when it is valid; ValueError otherwise. Run before the dict is stored."""
    # every method known and an object, every field passes its own rule
    validate(methods)
    # cross-field rules go here, on one method's full values
    for method, values in methods.items():
        if "min" in values and "max" in values and values["min"] > values["max"]:
            raise ValueError(f"review_methods.{method}.min must not exceed max")
    return methods


def loosens(current: dict, patch: dict) -> bool:
    """Whether `patch` loosens a method against its effective values: turning
    it off, lowering `min_block_lines` (smaller blocks count as moved),
    raising `max_cc_growth` or `min_confidence` (fewer findings), lowering
    `min_severity` (low < medium < high), lowering `min` or `max` or
    raising `lines_per_mutation` (fewer mutations), or lowering
    `min_percent` (less diff coverage asked)."""
    for method, values in patch.items():
        cur = current[method]
        if cur["enabled"] and values.get("enabled") is False:
            return True
        for name in ("min_block_lines", "min", "max", "min_percent"):
            floor = cur.get(name)
            if floor is not None and values.get(name, floor) < floor:
                return True
        for name in ("max_cc_growth", "min_confidence", "lines_per_mutation"):
            ceiling = cur.get(name)
            if ceiling is not None and values.get(name, ceiling) > ceiling:
                return True
        severity = cur.get("min_severity")
        if severity is not None and SEVERITIES.index(
            values.get("min_severity", severity)
        ) < SEVERITIES.index(severity):
            return True
    return False
