"""统一技能回执协议与动作能力推断（FastPath / ReplayGate / MCP 共享）。

核心解耦：
  - `skill_succeeded`（技能本身执行是否成功）：由 `classify_receipt()` 判定；
  - `task_completed`（用户最终目标是否完成）：由 `capability` 对齐 + `terminal_url_patterns` 共同判定。

推荐的 Layer-1 Composite 统一回执格式：
  {
      "outcome": "success" | "incomplete" | "failure",
      "data": {...},
      "reason": "",
      "next_action": None,
  }
"""

from __future__ import annotations

import re
from typing import Any, Literal, Sequence

from skillweaver.execution.safety_gate import (
    classify_skill_risk,
    is_irreversible_commit_skill,
)

ReceiptOutcome = Literal["success", "incomplete", "failure", "legacy_unknown", "invalid"]
SkillCapability = Literal["read", "search", "stage", "commit"]

VALID_OUTCOMES = frozenset({"success", "incomplete", "failure"})
VALID_CAPABILITIES = frozenset({"read", "search", "stage", "commit"})

_CAPABILITY_TAG_RE = re.compile(
    r"(?im)^\s*capability\s*[:：]\s*(read|search|stage|commit)\b"
)

_LEGACY_FAILURE_STATUSES = frozenset(
    {
        "fail",
        "failed",
        "failure",
        "error",
        "no_match",
        "not_found",
        "no_results",
        "empty",
        "empty_result",
        "blocked",
        "rejected",
        "timeout",
        "cancelled",
        "canceled",
        "validation_failed",
        "not_offered",
        "options_missing",
        "out_of_budget",
        "keyword_mismatch",
    }
)

_LEGACY_INCOMPLETE_STATUSES = frozenset(
    {
        "incomplete",
        "options_required",
        "needs_selection",
        "need_selection",
        "staged",
        "pending",
        "partial",
        "clicked_without_done",
        "in_progress",
        "requires_action",
        "selection_unverified",
        "purchase_unverified",
    }
)

_LEGACY_SUCCESS_STATUSES = frozenset(
    {
        "ok",
        "success",
        "succeeded",
        "purchased",
        "completed",
        "done",
        "submitted",
        "shipped",
        "updated",
        "created",
        "confirmed",
        "order_placed",
        "purchase_completed",
        "selected",
        "already_selected",
        "opened",
        "match",
    }
)

_READ_PREFIXES = (
    "inspect_",
    "read_",
    "get_",
    "view_",
    "show_",
    "check_",
    "audit_",
    "compare_",
    "extract_",
    "survey_",
    "prim_read_",
    "prim_extract_",
)
_SEARCH_PREFIXES = (
    "search_",
    "find_",
    "list_",
    "collect_",
    "browse_",
    "query_",
    "filter_",
    "prim_search_",
    "prim_next_",
)
_STAGE_PREFIXES = (
    "stage_",
    "configure_",
    "select_",
    "prepare_",
    "open_",
    "press_option",
    "prim_open_",
    "prim_select_",
    "prim_press_option",
    "prim_stage_",
    "prim_screen_",
)
_COMMIT_PREFIXES = (
    "buy_",
    "purchase_",
    "checkout_",
    "submit_",
    "place_",
    "delete_",
    "remove_",
    "publish_",
    "create_",
    "update_",
    "ship_",
    "resolve_",
    "merge_",
    "close_",
    "approve_",
    "refund_",
    "cancel_",
    "post_",
    "send_",
    "save_",
    "prim_click_buy",
)

_TASK_READ_ONLY_RE = re.compile(
    r"(?:\bdo\s+not\s+(?:click\s+['\"]?buy\s+now['\"]?|buy|purchase|submit|delete)\b|"
    r"\bread[- ]only\b|\bonly\s+inspect\b|\bjust\s+check\b)",
    re.IGNORECASE,
)
_TASK_COMMIT_RE = re.compile(
    r"\b(?:buy|purchase|place\s+order|order\s+for|checkout|buy\s+now|"
    r"delete|remove|submit|create|update|ship|refund|cancel|merge|"
    r"close|publish|post|send|resolve|approve|add\s+to\s+cart)\b",
    re.IGNORECASE,
)

_CAPABILITY_RANK: dict[SkillCapability, int] = {
    "read": 0,
    "search": 0,
    "stage": 1,
    "commit": 2,
}


def classify_receipt(value: Any) -> tuple[ReceiptOutcome, str]:
    """将任意技能返回值确定性分类为 `success` / `incomplete` / `failure` / `legacy_unknown` / `invalid`。"""
    if value is None:
        return "invalid", "Receipt is None"
    if isinstance(value, str):
        if value.strip():
            return "legacy_unknown", "Non-empty string receipt without structured outcome"
        return "invalid", "Empty string receipt"
    if isinstance(value, (list, tuple, set)):
        if len(value) > 0:
            return "legacy_unknown", f"Non-empty {type(value).__name__} receipt without structured outcome"
        return "invalid", f"Empty {type(value).__name__} receipt"
    if not isinstance(value, dict):
        return "legacy_unknown", f"Scalar {type(value).__name__} receipt"
    if len(value) == 0:
        return "invalid", "Empty dict receipt"

    # 1. 新统一协议：显式 `outcome` 字段
    if "outcome" in value:
        raw_outcome = str(value.get("outcome") or "").strip().lower()
        reason = str(value.get("reason") or "").strip()
        if raw_outcome not in VALID_OUTCOMES:
            return "invalid", f"Invalid receipt outcome={value.get('outcome')!r}"
        # 兼容可选 completed 布尔位：若显式 completed=False，不可判定为完成成功
        if raw_outcome == "success" and value.get("completed") is False:
            return "incomplete", reason or "Receipt declared outcome='success' with completed=False"
        return raw_outcome, reason or f"Receipt outcome={raw_outcome}"  # type: ignore[return-value]

    # 2. 旧协议兼容：显式失败/未完成信号优先
    if value.get("success") is False or value.get("ok") is False:
        reason = str(value.get("reason") or value.get("error") or value.get("message") or "").strip()
        return "failure", reason or "Legacy receipt reported success=False/ok=False"

    status_l = str(value.get("status") or "").strip().lower()
    if status_l in {"selected", "already_selected"} and value.get("pressed") is False:
        return "incomplete", "Option selection is not verified (pressed=False)"
    if status_l in _LEGACY_FAILURE_STATUSES:
        reason = str(value.get("reason") or value.get("detail") or value.get("message") or "").strip()
        return "failure", reason or f"Legacy failure status={status_l!r}"
    if status_l in _LEGACY_INCOMPLETE_STATUSES:
        reason = str(value.get("reason") or value.get("detail") or value.get("message") or "").strip()
        return "incomplete", reason or f"Legacy incomplete status={status_l!r}"

    # 3. 旧协议显式成功信号（保留与历史技能及测试的向后兼容）
    if (
        value.get("success") is True
        or value.get("ok") is True
        or value.get("bought") is True
        or value.get("configured") is True
        or value.get("landed_on_done") is True
        or status_l in _LEGACY_SUCCESS_STATUSES
    ):
        return "success", f"Legacy explicit success receipt (status={status_l or 'ok'})"

    return "legacy_unknown", "Legacy dict receipt without explicit outcome or success indicator"


def validate_skill_receipt(value: Any, *, require_unified: bool = False) -> tuple[bool, str]:
    """校验技能回执是否合法。"""
    outcome, reason = classify_receipt(value)
    if outcome == "invalid":
        return False, reason
    if require_unified and (not isinstance(value, dict) or "outcome" not in value):
        return False, "Receipt missing unified 'outcome' field ('success' | 'incomplete' | 'failure')"
    return True, reason


def is_fast_path_success_receipt(value: Any) -> bool:
    """FastPath 仅接受明确声明成功的回执，拒绝 failure / incomplete / legacy_unknown / invalid。"""
    outcome, _ = classify_receipt(value)
    return outcome == "success"


def infer_skill_capability(
    skill_name: str,
    docstring: str = "",
    source: str = "",
    kwargs: dict[str, Any] | None = None,
) -> SkillCapability:
    """静态确定性推断技能的动作能力等级（read / search / stage / commit）。"""
    # 1. 优先尊重 docstring 显式标注 `Capability: ...`
    if docstring:
        m = _CAPABILITY_TAG_RE.search(docstring)
        if m:
            cap = m.group(1).lower()
            if cap in VALID_CAPABILITIES:
                return cap  # type: ignore[return-value]

    low_name = (skill_name or "").strip().lower()

    # 2. 不可逆终态提交（含 buy=True 等显式写开关）
    is_irrev, _ = is_irreversible_commit_skill(skill_name, docstring=docstring, kwargs=kwargs)
    if is_irrev:
        return "commit"

    # 3. 确定性命名前缀映射
    if low_name.startswith(_READ_PREFIXES):
        return "read"
    if low_name.startswith(_SEARCH_PREFIXES):
        return "search"
    if low_name.startswith(_STAGE_PREFIXES):
        return "stage"
    if low_name.startswith(_COMMIT_PREFIXES):
        return "commit"

    # 4. 兜底回落到 safety_gate 风险分级
    risk, _ = classify_skill_risk(skill_name, docstring=docstring, kwargs=kwargs)
    if risk == "read_only":
        return "read"
    return "commit"


def infer_task_required_capability(
    task_string: str,
    terminal_url_patterns: Sequence[str] | None = None,
) -> SkillCapability:
    """确定性推断当前用户任务至少需要何种动作能力才能算完成。"""
    if terminal_url_patterns:
        return "commit"
    text = (task_string or "").strip()
    if not text:
        return "read"
    if _TASK_READ_ONLY_RE.search(text):
        return "read"
    if _TASK_COMMIT_RE.search(text):
        return "commit"
    return "read"


def capability_satisfies_task(
    skill_capability: SkillCapability,
    required_capability: SkillCapability,
) -> bool:
    """判断技能动作能力是否足以独立完成目标任务。"""
    return _CAPABILITY_RANK.get(skill_capability, 0) >= _CAPABILITY_RANK.get(required_capability, 0)
