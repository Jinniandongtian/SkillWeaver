"""写操作风险分级与安全策略门控（Agent Safety & HITL Guardrail）。

职责：
  对每一次技能调用做前置风险评估，区分：
    - `read_only`：纯查询/统计/筛选操作；
    - `standard_write`：常规单条记录修改（如单订单发货、单商品改库存、普通工单跟进）；
    - `high_risk_write`：不可逆或大范围影响操作（删除、联动订单退款、>30% 大额折扣、批量写操作、极低异常定价）。

  支持三种执行策略：
    - `audit`（默认评测模式）：全放行，但完整落盘风险等级与原因供可观测审计；
    - `dry_run`：拦截 `high_risk_write`，返回模拟预览而不实际写入数据库；
    - `strict`：拦截 `high_risk_write`，明确要求人类二次审批（Human-in-the-Loop）。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

RiskLevel = Literal["read_only", "standard_write", "high_risk_write"]
SafetyPolicy = Literal["audit", "dry_run", "strict"]

_READ_PREFIXES = (
    "get_",
    "list_",
    "find_",
    "search_",
    "filter_",
    "read_",
    "count_",
    "check_",
    "view_",
    "audit_",
    "compare_",
    "inspect_",
    "batch_check_",
)
_WRITE_KEYWORDS = (
    "update",
    "create",
    "add",
    "ship",
    "set_",
    "mark_",
    "apply",
    "bulk",
    "reassign",
    "refund",
    "delete",
    "remove",
    "cancel",
    "close",
    "resolve",
    "buy",
    "purchase",
    "checkout",
    "place_order",
    "submit_order",
    "confirm_order",
    "pay_",
    "payment",
)
_DELETE_KEYWORDS = ("delete", "remove", "drop", "purge", "destroy")
_BULK_KEYWORDS = ("bulk_", "batch_", "apply_category_", "mass_")
_IRREVERSIBLE_COMMIT_TOKENS = frozenset(
    {
        "buy",
        "purchase",
        "checkout",
        "pay",
        "payment",
    }
)
_IRREVERSIBLE_COMMIT_PHRASES = (
    "place_order",
    "submit_order",
    "confirm_order",
    "complete_order",
    "complete_purchase",
    "buy_now",
)
_IRREVERSIBLE_COMMIT_BOOL_ARGS = frozenset(
    {
        "buy",
        "purchase",
        "checkout",
        "place_order",
        "submit_order",
        "confirm_purchase",
        "commit",
    }
)


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return False


def is_irreversible_commit_skill(
    skill_name: str,
    docstring: str = "",
    kwargs: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """确定性判定某次技能调用是否属于不可逆终态提交（下单/付款/删库/退款等）。

    注意：对于 `audit_*` / `get_*` / `compare_*` 等显式只读前缀（且未显式传入 `buy=True` 等写开关），
    不会被误判为不可逆提交（避免 `get_product_profile(..., audit_buy_now=False)` 这类只读技能误触发）。
    """
    low_name = (skill_name or "").strip().lower()
    tokens = set(t for t in re.split(r"[^a-z0-9]+", low_name) if t)
    args = kwargs or {}
    reasons: list[str] = []

    is_explicit_read_prefix = low_name.startswith(_READ_PREFIXES)

    # 1. 显式删除类操作
    if any(k in low_name for k in _DELETE_KEYWORDS):
        reasons.append(f"Destructive/deletion operation detected in skill '{skill_name}'.")

    # 2. 技能名命中不可逆下单/付款/结账动作（排除只读审计/查询前缀）
    if not is_explicit_read_prefix:
        matched_tokens = sorted(tokens & _IRREVERSIBLE_COMMIT_TOKENS)
        matched_phrases = [p for p in _IRREVERSIBLE_COMMIT_PHRASES if p in low_name]
        if matched_tokens or matched_phrases:
            hits = ", ".join(matched_tokens + matched_phrases)
            reasons.append(
                f"Irreversible transaction/commit operation detected in skill '{skill_name}' ({hits})."
            )

    # 3. 参数中显式打开了不可逆提交或退款开关（如 configure_product_options(..., buy=True)）
    for k, v in args.items():
        lk = str(k).strip().lower()
        if lk in _IRREVERSIBLE_COMMIT_BOOL_ARGS and _is_truthy_flag(v):
            reasons.append(f"Irreversible commit flag enabled ({k}={v!r}).")
        if "refund" in lk and _is_truthy_flag(v):
            reasons.append(f"Financial refund triggered ({k}={v!r}).")
        if lk == "status" and isinstance(v, str) and v.strip().lower() in ("refunded", "cancelled"):
            reasons.append(f"High-impact status transition ({k}={v!r}).")

    return bool(reasons), reasons


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class SafetyDecision:
    skill_name: str
    risk_level: RiskLevel
    policy: SafetyPolicy
    allowed: bool
    action: str  # "allowed" | "allowed_with_audit" | "dry_run_blocked" | "blocked_requires_approval"
    reasons: list[str] = field(default_factory=list)
    kwargs_preview: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_skill_risk(
    skill_name: str,
    docstring: str = "",
    kwargs: dict[str, Any] | None = None,
) -> tuple[RiskLevel, list[str]]:
    """基于技能名、文档与实参值综合评估本次调用的风险等级。"""
    low_name = skill_name.lower()
    args = kwargs or {}
    high_risk_reasons: list[str] = []

    # 1. 不可逆终态提交（删除、下单/购买/付款、联动退款、退单状态切换）
    is_irrev, irrev_reasons = is_irreversible_commit_skill(
        skill_name, docstring=docstring, kwargs=args
    )
    if is_irrev:
        high_risk_reasons.extend(irrev_reasons)

    # 2. 批量写操作（单次影响多条业务记录；排除 batch_check_* 等纯只读批量巡检）
    if any(k in low_name for k in _BULK_KEYWORDS) and not low_name.startswith("batch_check_"):
        high_risk_reasons.append(f"Bulk mutation skill '{skill_name}' affects multiple records at once.")

    # 3. 金额/折扣异常阈值
    for k, v in args.items():
        lk = k.lower()
        # 超大折扣（> 30%）或极低异常定价（< 1.0）
        if "discount" in lk and v is not None:
            try:
                if float(v) > 30.0:
                    high_risk_reasons.append(f"High discount exceeds 30% safety threshold ({k}={v}).")
            except (TypeError, ValueError):
                pass
        if lk in ("price", "unit_price", "new_price") and v is not None:
            try:
                if float(v) < 1.0:
                    high_risk_reasons.append(f"Abnormally low price (< $1.00) detected ({k}={v}).")
            except (TypeError, ValueError):
                pass

    if high_risk_reasons:
        return "high_risk_write", high_risk_reasons

    # 判断是否为纯只读技能
    if low_name.startswith(_READ_PREFIXES) and not any(w in low_name for w in _WRITE_KEYWORDS):
        return "read_only", ["Read-only query operation."]

    return "standard_write", [f"Standard single-record write operation via '{skill_name}'."]


def evaluate_safety_policy(
    skill_name: str,
    docstring: str = "",
    kwargs: dict[str, Any] | None = None,
    policy: SafetyPolicy = "audit",
) -> SafetyDecision:
    """按配置的安全策略对技能调用做出放行 / Dry-Run / 人工审批拦截判定。"""
    risk_level, reasons = classify_skill_risk(skill_name, docstring=docstring, kwargs=kwargs)
    safe_preview = {k: repr(v)[:120] for k, v in (kwargs or {}).items()}

    if risk_level != "high_risk_write":
        return SafetyDecision(
            skill_name=skill_name,
            risk_level=risk_level,
            policy=policy,
            allowed=True,
            action="allowed",
            reasons=reasons,
            kwargs_preview=safe_preview,
        )

    if policy == "audit":
        return SafetyDecision(
            skill_name=skill_name,
            risk_level=risk_level,
            policy=policy,
            allowed=True,
            action="allowed_with_audit",
            reasons=reasons,
            kwargs_preview=safe_preview,
        )

    if policy == "dry_run":
        return SafetyDecision(
            skill_name=skill_name,
            risk_level=risk_level,
            policy=policy,
            allowed=False,
            action="dry_run_blocked",
            reasons=reasons + ["Blocked execution under dry_run policy (preview only, no DB mutation)."],
            kwargs_preview=safe_preview,
        )

    # policy == "strict"
    return SafetyDecision(
        skill_name=skill_name,
        risk_level=risk_level,
        policy=policy,
        allowed=False,
        action="blocked_requires_approval",
        reasons=reasons + ["Blocked under strict HITL safety policy; human approval required before execution."],
        kwargs_preview=safe_preview,
    )
