import inspect
from typing import Any


def close_unawaited_coroutines(obj: Any, _seen: set[int] | None = None) -> int:
    """Recursively close any unawaited coroutines inside nested containers to prevent RuntimeWarning."""
    if _seen is None:
        _seen = set()
    obj_id = id(obj)
    if obj_id in _seen:
        return 0

    if inspect.iscoroutine(obj):
        _seen.add(obj_id)
        try:
            obj.close()
        except Exception:
            pass
        return 1

    if isinstance(obj, (list, tuple, set)):
        _seen.add(obj_id)
        return sum(close_unawaited_coroutines(item, _seen) for item in obj)

    if isinstance(obj, dict):
        _seen.add(obj_id)
        closed = 0
        for k, v in obj.items():
            closed += close_unawaited_coroutines(k, _seen)
            closed += close_unawaited_coroutines(v, _seen)
        return closed

    return 0


def find_unawaited_coroutines(
    obj: Any, path: str = "retval", _seen: set[int] | None = None
) -> list[str]:
    """Return dotted/indexed paths of any unawaited coroutines inside nested containers."""
    if _seen is None:
        _seen = set()
    obj_id = id(obj)
    if obj_id in _seen:
        return []

    if inspect.iscoroutine(obj):
        _seen.add(obj_id)
        return [path]

    found: list[str] = []
    if isinstance(obj, (list, tuple)):
        _seen.add(obj_id)
        for i, item in enumerate(obj):
            found.extend(find_unawaited_coroutines(item, f"{path}[{i}]", _seen))
    elif isinstance(obj, set):
        _seen.add(obj_id)
        for i, item in enumerate(obj):
            found.extend(find_unawaited_coroutines(item, f"{path}<set:{i}>", _seen))
    elif isinstance(obj, dict):
        _seen.add(obj_id)
        for k, v in obj.items():
            found.extend(find_unawaited_coroutines(k, f"{path}.key({repr(k)})", _seen))
            found.extend(find_unawaited_coroutines(v, f"{path}[{repr(k)}]", _seen))
    return found


async def deep_await(obj: Any, awaits: list[str], path: str = "retval") -> Any:
    """Recursively await coroutines inside list/tuple/dict/set return values.

    If awaiting any nested coroutine raises an exception, closes all remaining unawaited
    coroutines in the structure before re-raising so no RuntimeWarning leaks.
    """
    try:
        if type(obj) is list:
            out_list = []
            for i, o in enumerate(obj):
                try:
                    out_list.append(await deep_await(o, awaits, f"{path}[{i}]"))
                except BaseException:
                    for rem in obj[i + 1 :]:
                        close_unawaited_coroutines(rem)
                    raise
            return out_list
        elif type(obj) is tuple:
            out_items = []
            for i, o in enumerate(obj):
                try:
                    out_items.append(await deep_await(o, awaits, f"{path}[{i}]"))
                except BaseException:
                    for rem in obj[i + 1 :]:
                        close_unawaited_coroutines(rem)
                    raise
            return tuple(out_items)
        elif type(obj) is set:
            items = list(obj)
            out_set_items = []
            for i, o in enumerate(items):
                try:
                    out_set_items.append(await deep_await(o, awaits, f"{path}<set:{i}>"))
                except BaseException:
                    for rem in items[i + 1 :]:
                        close_unawaited_coroutines(rem)
                    raise
            return set(out_set_items)
        elif type(obj) is dict:
            entries = list(obj.items())
            out_dict: dict[Any, Any] = {}
            for idx, (k, v) in enumerate(entries):
                try:
                    awaited_v = await deep_await(v, awaits, f"{path}[{repr(k)}]")
                    out_dict[k] = awaited_v
                except BaseException:
                    for _, rem_v in entries[idx + 1 :]:
                        close_unawaited_coroutines(rem_v)
                    raise
            return out_dict
        elif inspect.iscoroutine(obj):
            awaits.append(path)
            result = await obj
            return await deep_await(result, awaits, f"(await {path})")
        else:
            return obj
    except BaseException:
        close_unawaited_coroutines(obj)
        raise
