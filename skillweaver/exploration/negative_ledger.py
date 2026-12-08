"""失败任务负向台账（Tiered Negative Ledger：分级封禁 + 冷却期 + 重试预算 + 成功消账）。

设计原则（避免“一次偶发失败即永久拉黑核心技能”）：
  1. 硬不可行失败（unsupported_feature）：站点确实无此功能 -> 立即永久封禁（blocked）；
  2. 可恢复执行失败（runtime_error / stuck_loop / execution_failed / refused_missing_params）：
     - 先进入冷静期（cooldown）：短暂停提若干轮，避免连续撞墙浪费算力；
     - 冷静期过后转为可带着失败教训重试（retryable），鼓励模型换策略攻克；
     - 同一任务累计失败达到 `max_retries` 次后，升级为永久封禁（blocked）；
  3. 自动消账（mark_resolved）：一旦某任务后续重试成功，自动标为 resolved，退出负向提示。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from typing import Literal

LedgerStatus = Literal["blocked", "cooldown", "resolved"]

_NORM_RE = re.compile(r"[^a-z0-9]+")


def _normalize_task_text(task: str) -> str:
    return _NORM_RE.sub(" ", task.lower()).strip()


def _tasks_match(task_a: str, task_b: str) -> bool:
    na = _normalize_task_text(task_a)
    nb = _normalize_task_text(task_b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta = set(na.split())
    tb = set(nb.split())
    union = ta | tb
    return bool(union) and (len(ta & tb) / len(union)) >= 0.65


@dataclass
class NegativeLedgerEntry:
    iteration: int
    task: str
    category: str  # "unsupported_feature" | "runtime_error" | "stuck_loop" | "refused_missing_params" | "execution_failed"
    reason: str
    attempts: int = 1
    status: LedgerStatus = "cooldown"
    cooldown_until: int | None = None


class NegativeLedger:
    def __init__(
        self,
        entries: list[NegativeLedgerEntry] | None = None,
        cooldown_iters: int = 2,
        runtime_cooldown_iters: int = 1,
        max_retries: int = 2,
    ):
        self.entries: list[NegativeLedgerEntry] = list(entries or [])
        self.cooldown_iters = max(0, cooldown_iters)
        self.runtime_cooldown_iters = max(0, runtime_cooldown_iters)
        self.max_retries = max(1, max_retries)

    def record(self, iteration: int, task: str, category: str, reason: str) -> NegativeLedgerEntry:
        cleaned_task = task.strip()
        cleaned_reason = " ".join(reason.strip().split())[:280]

        existing = next(
            (e for e in self.entries if e.status != "resolved" and _tasks_match(e.task, cleaned_task)),
            None,
        )
        if existing is not None:
            existing.iteration = iteration
            existing.category = category
            existing.reason = cleaned_reason
            existing.attempts += 1
            entry = existing
        else:
            entry = NegativeLedgerEntry(
                iteration=iteration,
                task=cleaned_task,
                category=category,
                reason=cleaned_reason,
                attempts=1,
            )
            self.entries.append(entry)

        if category == "unsupported_feature" or entry.attempts >= self.max_retries:
            entry.status = "blocked"
            entry.cooldown_until = None
        else:
            cd = self.runtime_cooldown_iters if category == "runtime_error" else self.cooldown_iters
            entry.status = "cooldown"
            entry.cooldown_until = iteration + cd

        return entry

    def mark_resolved(self, task: str, iteration: int) -> bool:
        """若曾失败的任务在后续重试中成功，自动消账，不再出现在负向约束中。"""
        resolved_any = False
        for entry in self.entries:
            if entry.status != "resolved" and _tasks_match(entry.task, task):
                entry.status = "resolved"
                entry.cooldown_until = None
                entry.reason = f"Resolved at iter_{iteration} (previous failure: {entry.reason})"[:280]
                resolved_any = True
        return resolved_any

    def to_prompt_block(
        self,
        current_iteration: int | None = None,
        max_entries: int = 12,
    ) -> str:
        active = [e for e in self.entries if e.status != "resolved"]
        if not active:
            return ""
        if current_iteration is None:
            current_iteration = max(e.iteration for e in active) + 1

        recent = active[-max_entries:]
        blocked_or_cooling: list[NegativeLedgerEntry] = []
        retryable: list[NegativeLedgerEntry] = []

        for entry in recent:
            if entry.status == "blocked":
                blocked_or_cooling.append(entry)
            elif entry.cooldown_until is not None and current_iteration <= entry.cooldown_until:
                blocked_or_cooling.append(entry)
            else:
                retryable.append(entry)

        sections: list[str] = []
        if blocked_or_cooling:
            lines = [
                "DO NOT propose these tasks right now (either permanently unsupported, retry budget exhausted, or still in cooldown):"
            ]
            for e in blocked_or_cooling:
                tag = (
                    f"BLOCKED ({e.category}, attempts={e.attempts})"
                    if e.status == "blocked"
                    else f"COOLDOWN until iter_{e.cooldown_until} ({e.category})"
                )
                lines.append(f" - [iter_{e.iteration} | {tag}] {e.task} -> {e.reason}")
            sections.append("\n".join(lines))

        if retryable:
            lines = [
                "Previously failed recoverable tasks whose cooldown has expired (you MAY retry them with a different approach informed by the lesson below):"
            ]
            for e in retryable:
                lines.append(
                    f" - [iter_{e.iteration} | RETRYABLE ({e.category}, attempts={e.attempts}/{self.max_retries})] {e.task} -> Lesson: {e.reason}"
                )
            sections.append("\n".join(lines))

        return "\n\n".join(sections)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump([asdict(e) for e in self.entries], f, indent=2, ensure_ascii=False)

    @classmethod
    def load(cls, path: str) -> "NegativeLedger":
        if not os.path.exists(path):
            return cls()
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        entries: list[NegativeLedgerEntry] = []
        for item in raw:
            # 兼容旧版 4 字段 negative_ledger.json
            entries.append(
                NegativeLedgerEntry(
                    iteration=item["iteration"],
                    task=item["task"],
                    category=item["category"],
                    reason=item["reason"],
                    attempts=item.get("attempts", 1),
                    status=item.get(
                        "status",
                        "blocked" if item["category"] == "unsupported_feature" else "cooldown",
                    ),
                    cooldown_until=item.get("cooldown_until"),
                )
            )
        return cls(entries)


def classify_explore_failure(actions: list[dict], reason: str) -> str:
    """对探索失败进行结构化归因，便于负向台账分级处置与 Badcase 统计。"""
    if any("loop_guard_abort" in a for a in actions):
        return "stuck_loop"
    last_term = (actions[-1].get("terminate_with_result", "") if actions else "").lower()
    if any(
        phrase in last_term
        for phrase in (
            "please provide",
            "weren't provided",
            "was not provided",
            "need more information",
        )
    ):
        return "refused_missing_params"
    if any(
        phrase in reason.lower() or phrase in last_term
        for phrase in (
            "does not exist",
            "no option",
            "unsupported",
            "no form",
            "cannot create",
        )
    ):
        return "unsupported_feature"
    return "execution_failed"
