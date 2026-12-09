"""JSON audit snapshots without copying or inspecting live browser/runtime objects."""

from __future__ import annotations

import math
from dataclasses import fields
from typing import Any


def _runtime_label(value: Any) -> str:
    kind = type(value)
    # Do not call repr(), __dict__, model_dump(), or deepcopy() on runtime handles.
    return f"<non-JSON object: {kind.__module__}.{kind.__qualname__}>"


def to_json_safe(
    value: Any, *, _ancestors: set[int] | None = None, _depth: int = 0
) -> Any:
    """Copy only JSON/container data; replace opaque handles, cycles and nonfinite values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else f"<non-finite float: {value}>"
    if not isinstance(value, (dict, list, tuple, set, frozenset)):
        return _runtime_label(value)
    if _depth >= 64:
        return "<maximum JSON nesting exceeded>"
    ancestors = set() if _ancestors is None else _ancestors
    identity = id(value)
    if identity in ancestors:
        return "<circular reference>"
    ancestors.add(identity)
    try:
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if isinstance(key, str):
                    label = key
                elif key is None:
                    label = "null"
                elif isinstance(key, bool):
                    label = "true" if key else "false"
                elif isinstance(key, (int, float)):
                    label = str(key)
                else:
                    label = _runtime_label(key)
                base = label
                duplicate = 1
                while label in result:
                    label = f"{base} [duplicate key {duplicate}]"
                    duplicate += 1
                result[label] = to_json_safe(
                    item, _ancestors=ancestors, _depth=_depth + 1
                )
            return result
        return [
            to_json_safe(item, _ancestors=ancestors, _depth=_depth + 1)
            for item in value
        ]
    finally:
        ancestors.remove(identity)


def dataclass_to_json_dict(value: Any) -> dict[str, Any]:
    """Take a shallow field snapshot, then sanitize containers without dataclasses.asdict."""
    return to_json_safe(
        {field.name: getattr(value, field.name) for field in fields(value)}
    )
