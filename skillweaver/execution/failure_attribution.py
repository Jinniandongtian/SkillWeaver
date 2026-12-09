"""Receipt format and execution/page evidence are separate classification inputs."""

from __future__ import annotations
from typing import Any, Literal

FailureCategory = Literal[
    "filter_miss", "needs_followup", "arg_error", "locator_or_env", "no_progress_void"
]
FILTER_MISS_STATUSES = frozenset(
    {
        "no_match",
        "not_found",
        "no_results",
        "out_of_budget",
        "keyword_mismatch",
        "empty",
        "empty_result",
    }
)
FOLLOWUP_STATUSES = frozenset(
    {
        "options_required",
        "needs_selection",
        "need_selection",
        "staged",
        "incomplete",
        "partial",
        "options_missing",
        "selection_unverified",
        "purchase_unverified",
        "pending",
        "requires_action",
    }
)


def classify_failure(
    *,
    status_label: str,
    receipt_class: str,
    output: Any,
    exception: Any = None,
    validation_error: str = "",
    page_unchanged: bool = False,
    void_streak: int = 0,
    allow_void_return: bool = False,
) -> FailureCategory | None:
    if validation_error:
        return "arg_error"
    if exception is not None:
        kind = str(
            exception.get("type", "")
            if isinstance(exception, dict)
            else type(exception).__name__
        ).lower()
        if kind in {
            "typeerror",
            "valueerror",
            "keyerror",
            "syntaxerror",
            "toolvalidationerror",
            "nameerror",
            "attributeerror",
            "unawaitedcoroutine",
        }:
            return "arg_error"
        return "locator_or_env"
    status = status_label.lower().strip()
    if status in FILTER_MISS_STATUSES:
        return "filter_miss"
    if status in FOLLOWUP_STATUSES:
        return "needs_followup"
    if status in {"not_offered", "validation_error"}:
        return "arg_error"
    if receipt_class == "incomplete":
        return "needs_followup"
    if receipt_class == "failure":
        return "locator_or_env"
    if receipt_class == "invalid" and output is not None:
        return "arg_error"
    if output is None and page_unchanged and void_streak >= 2 and not allow_void_return:
        return "no_progress_void"
    return None
