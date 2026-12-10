from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TypeAlias

JSONScalar: TypeAlias = None | bool | int | float | str
JSONValue: TypeAlias = JSONScalar | list["JSONValue"] | dict[str, "JSONValue"]
JSONObject: TypeAlias = dict[str, JSONValue]


class ModelValidationError(ValueError):
    """Raised when a value cannot safely cross a model boundary."""


def json_compatible_copy(value: object, *, max_depth: int = 16) -> JSONValue:
    """Validate and copy a value into ordinary JSON-compatible containers."""
    if max_depth < 0:
        raise ValueError("max_depth must be non-negative")
    return _copy_json_value(value, depth=0, max_depth=max_depth, active=set())


def json_object_copy(
    value: object, *, max_depth: int = 16
) -> JSONObject:
    if not isinstance(value, Mapping):
        raise ModelValidationError("expected a JSON object")
    copied = json_compatible_copy(value, max_depth=max_depth)
    if not isinstance(copied, dict):
        raise ModelValidationError("expected a JSON object")
    return copied


def _copy_json_value(
    value: object, *, depth: int, max_depth: int, active: set[int]
) -> JSONValue:
    if depth > max_depth:
        raise ModelValidationError("JSON value exceeds maximum nesting depth")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ModelValidationError("JSON numbers must be finite")
        return value

    if isinstance(value, Mapping):
        identity = id(value)
        if identity in active:
            raise ModelValidationError("cyclic JSON values are not supported")
        active.add(identity)
        try:
            result: JSONObject = {}
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ModelValidationError("JSON object keys must be strings")
                result[key] = _copy_json_value(
                    child, depth=depth + 1, max_depth=max_depth, active=active
                )
            return result
        finally:
            active.remove(identity)

    if isinstance(value, list):
        identity = id(value)
        if identity in active:
            raise ModelValidationError("cyclic JSON values are not supported")
        active.add(identity)
        try:
            return [
                _copy_json_value(child, depth=depth + 1, max_depth=max_depth, active=active)
                for child in value
            ]
        finally:
            active.remove(identity)

    raise ModelValidationError(f"unsupported JSON value type: {type(value).__name__}")
