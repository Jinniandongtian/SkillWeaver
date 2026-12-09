"""运行期无进展死循环检测与熔断器（LoopGuard）。

核心机制（两级策略）：
  1. 软警告（Soft Warning）：连续 `warn_after`（默认 2）步页面状态指纹无任何变化，
     或重复执行完全相同的动作且页面无变化 -> 向下一轮 Prompt 注入结构化提示，
     引导 Agent 主动切到列表页验证持久化，或承认功能不存在而提前收口；
  2. 硬熔断（Hard Abort）：连续 `abort_after`（默认 3）步页面状态指纹仍无任何变化 ->
     立即终止当前任务循环，防止白白跑满 10 步烧 Token。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal


def _normalize_code(code: str) -> str:
    """移除注释与多余空白，便于识别语义等价的重复动作代码。"""
    lines = []
    for line in code.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            lines.append(re.sub(r"\s+", " ", stripped))
    return "\n".join(lines)


def compute_state_signature(relative_url: str, axtree_string: str) -> str:
    """计算当前网页状态的稳定哈希指纹（URL + 精简无障碍树）。"""
    payload = f"{relative_url}\n{axtree_string}".encode("utf-8", errors="ignore")
    return hashlib.sha256(payload).hexdigest()[:16]


@dataclass
class LoopGuardDecision:
    status: Literal["ok", "warn", "abort"]
    no_progress_streak: int
    repeated_action_streak: int
    semantic_failure_streak: int = 0
    warning_message: str | None = None
    abort_reason: str | None = None


class LoopGuard:
    def __init__(
        self,
        warn_after: int = 2,
        abort_after: int = 3,
        semantic_warn_after: int = 2,
        semantic_abort_after: int = 5,
    ):
        if warn_after < 1 or abort_after <= warn_after:
            raise ValueError("Require 1 <= warn_after < abort_after")
        if semantic_warn_after < 1 or semantic_abort_after <= semantic_warn_after:
            raise ValueError("Require 1 <= semantic_warn_after < semantic_abort_after")
        self.warn_after = warn_after
        self.abort_after = abort_after
        self.semantic_warn_after = semantic_warn_after
        self.semantic_abort_after = semantic_abort_after
        self.last_state_sig: str | None = None
        self.last_action_sig: str | None = None
        self.no_progress_streak: int = 0
        self.repeated_action_streak: int = 0
        self.semantic_failure_streak: int = 0
        self.last_semantic_failure_sig: str | None = None
        self.events: list[dict] = []

    def reset_initial_state(self, relative_url: str, axtree_string: str) -> None:
        self.last_state_sig = compute_state_signature(relative_url, axtree_string)
        self.last_action_sig = None
        self.no_progress_streak = 0
        self.repeated_action_streak = 0
        self.semantic_failure_streak = 0
        self.last_semantic_failure_sig = None

    def observe_step(
        self,
        step: int,
        action_code: str,
        relative_url: str,
        axtree_string: str,
        had_exception: bool = False,
        semantic_failure_signature: str | None = None,
        allow_unchanged_state: bool = False,
    ) -> LoopGuardDecision:
        state_sig = compute_state_signature(relative_url, axtree_string)
        action_sig = _normalize_code(action_code)

        if not allow_unchanged_state and self.last_state_sig is not None and state_sig == self.last_state_sig:
            self.no_progress_streak += 1
        else:
            self.no_progress_streak = 0

        if not allow_unchanged_state and self.last_action_sig is not None and action_sig and action_sig == self.last_action_sig:
            self.repeated_action_streak += 1
        else:
            self.repeated_action_streak = 0

        # 语义失败连击追踪：即使用户微调 query 换了不同 URL，只要连续返回语义失败仍会被捕获
        if semantic_failure_signature:
            self.semantic_failure_streak += 1
            self.last_semantic_failure_sig = semantic_failure_signature
        else:
            self.semantic_failure_streak = 0
            self.last_semantic_failure_sig = None

        self.last_state_sig = state_sig
        self.last_action_sig = action_sig

        # 触发硬熔断条件：连续页面无变化、重复同一动作、或连续语义失败达到止损上限
        if (
            self.no_progress_streak >= self.abort_after
            or self.repeated_action_streak >= self.abort_after
            or self.semantic_failure_streak >= self.semantic_abort_after
        ):
            reason = (
                f"LoopGuard hard abort at step {step}: "
                f"no_progress_streak={self.no_progress_streak}, "
                f"repeated_action_streak={self.repeated_action_streak}, "
                f"semantic_failure_streak={self.semantic_failure_streak} "
                f"(last_semantic={self.last_semantic_failure_sig}, url={relative_url})."
            )
            self.events.append({"step": step, "status": "abort", "reason": reason})
            return LoopGuardDecision(
                status="abort",
                no_progress_streak=self.no_progress_streak,
                repeated_action_streak=self.repeated_action_streak,
                semantic_failure_streak=self.semantic_failure_streak,
                abort_reason=reason,
            )

        # 触发软警告条件：页面无变化、动作重复无变化、或语义连续失败达到警告阈值
        if (
            self.no_progress_streak >= self.warn_after
            or (self.repeated_action_streak >= 1 and self.no_progress_streak >= 1)
        ):
            msg = (
                f"[LoopGuard Warning] Your last {max(self.no_progress_streak, self.repeated_action_streak + 1)} "
                f"step(s) produced NO change in URL or page accessibility tree (still on {relative_url!r}). "
                "Do NOT repeat the same click/action again! "
                "Verify any already-submitted update before repeating writes. "
                "When a target needs follow-up, inspect its current controls instead of restarting search. "
                "If the target feature/button does not exist on this site, stop immediately with `terminate_with_result`."
            )
            if had_exception:
                msg += " Note: your previous step raised an exception—change your selector or strategy."
            self.events.append({"step": step, "status": "warn", "reason": msg})
            return LoopGuardDecision(
                status="warn",
                no_progress_streak=self.no_progress_streak,
                repeated_action_streak=self.repeated_action_streak,
                semantic_failure_streak=self.semantic_failure_streak,
                warning_message=msg,
            )

        if self.semantic_failure_streak >= self.semantic_warn_after:
            msg = (
                f"[LoopGuard Semantic Warning] Your last {self.semantic_failure_streak} step(s) "
                f"ended in non-success receipts (latest: `{self.last_semantic_failure_sig}`). "
                "Follow the working-memory failure category: repair arguments when invalid, "
                "use currently available alternatives when capabilities do not fit, and "
                "inspect the current page before retrying. Do not restart search after a target was found."
            )
            self.events.append({"step": step, "status": "warn", "reason": msg})
            return LoopGuardDecision(
                status="warn",
                no_progress_streak=self.no_progress_streak,
                repeated_action_streak=self.repeated_action_streak,
                semantic_failure_streak=self.semantic_failure_streak,
                warning_message=msg,
            )

        return LoopGuardDecision(
            status="ok",
            no_progress_streak=self.no_progress_streak,
            repeated_action_streak=self.repeated_action_streak,
            semantic_failure_streak=self.semantic_failure_streak,
        )
