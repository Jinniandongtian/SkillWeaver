"""Stagehand 风格生产期单步自愈与 AST 定点热修模块（Self-Healing + AST Hotfix）。

核心闭环（Exp 3C）：
  当生产期调用已验证 Skill 遇到前端 UI 改版（按钮改名、DOM 结构微调、全局搜索框挤占索引等）：
    1. 运行期 `patches.py` 拦截 Playwright Timeout/strict-mode 异常，现场基于当前 A11y 树单步自愈完成本次交互，
       并产出经过实时 DOM 唯一性校验的新 `locator_code`（如 `page.get_by_role('button', name='Save Order Changes')`）；
    2. 本模块零额外 LLM Token，使用 Python AST 精准定位目标技能函数出错行上的旧 Locator 表达式，
       将其定点替换为新 `locator_code`，完整保留原函数签名、参数流、控制流与 `return` 回执；
    3. 防过拟合 + 静态质量门控：
       - 若旧 Locator 依赖了业务参数（如 `order_number`/`sku`），严禁被硬编码字面量替换（防止单次样本过拟合）；
       - 执行 `check_code(..., enforce_quality_gates=True)` 确保语法、参数覆盖与回执规范全通过；
    4. 通过后立刻提交为三态版本库的新 `Verified` 版本（旧版自动归档为 `Deprecated` 支持一键回滚），
       并热更新内存 `KnowledgeBase`，后续同类任务直接 0 超时、0 救场毫秒级直通！
"""

from __future__ import annotations

import ast
import copy
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.knowledge_base.code_verification import check_code

_ACTION_ALIASES: dict[str, set[str]] = {
    "select": {"select", "select_option"},
    "select_option": {"select", "select_option"},
    "wait_for": {"wait_for", "wait_for_selector"},
    "wait_for_selector": {"wait_for", "wait_for_selector"},
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class HotfixEvent:
    skill_name: str
    applied: bool
    reason: str
    action_name: str = ""
    offset_line: int = -1
    old_line: str = ""
    new_locator: str = ""
    old_version: int | None = None
    new_version: int | None = None
    task_id: str = ""
    step: int = 0
    timestamp: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_loaded_names(node: ast.AST) -> set[str]:
    return {
        n.id
        for n in ast.walk(node)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }


def _collect_business_params(fn_node: ast.AsyncFunctionDef | ast.FunctionDef) -> set[str]:
    params: set[str] = set()
    for arg in (
        list(fn_node.args.posonlyargs)
        + list(fn_node.args.args)
        + list(fn_node.args.kwonlyargs)
    ):
        if arg.arg != "page":
            params.add(arg.arg)
    if fn_node.args.vararg:
        params.add(fn_node.args.vararg.arg)
    if fn_node.args.kwarg:
        params.add(fn_node.args.kwarg.arg)
    return params


def patch_locator_in_function_ast(
    fn_source: str,
    offset_line: int,
    action_name: str,
    new_locator_code: str,
) -> tuple[str | None, str]:
    """零 LLM Token 的 AST 定点定位器热修。

    Args:
        fn_source: 目标技能函数源码（从 `async def ...` 开始）。
        offset_line: 0-based 相对行号（与 `patches.py` 的 `error_function_offset_line` 对齐）。
        action_name: 出错的 Playwright 动作名（如 `click` / `fill` / `select_option`）。
        new_locator_code: `patches.py` 现场验证通过的新 Locator 表达式（以 `page.` 开头）。

    Returns:
        `(patched_source, message)`；若无法安全定点热修则返回 `(None, reason)`。
    """
    try:
        tree = ast.parse(fn_source)
    except SyntaxError as e:
        return None, f"Failed to parse target skill source: {e}"

    fn_nodes = [
        n for n in tree.body if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))
    ]
    if not fn_nodes:
        return None, "No function definition found in target source."
    fn_node = fn_nodes[0]
    business_params = _collect_business_params(fn_node)

    try:
        new_loc_expr = ast.parse(new_locator_code.strip(), mode="eval").body
    except SyntaxError as e:
        return None, f"Invalid replacement locator expression: {e}"

    allowed_attrs = _ACTION_ALIASES.get(action_name, {action_name})
    target_lineno = offset_line + 1  # patches.py offset is 0-based; AST lineno is 1-based

    # 收集覆盖 target_lineno 且方法名匹配的 ast.Call 节点，优先取跨度最窄（最内层）的调用
    candidates: list[ast.Call] = []
    for node in ast.walk(fn_node):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in allowed_attrs
        ):
            start_ln = getattr(node, "lineno", -1)
            end_ln = getattr(node, "end_lineno", start_ln)
            if start_ln <= target_lineno <= end_ln:
                candidates.append(node)

    if not candidates:
        return (
            None,
            f"No matching '.{action_name}(...)' call found at line {target_lineno} (offset {offset_line}).",
        )

    candidates.sort(
        key=lambda c: (
            (getattr(c, "end_lineno", c.lineno) - c.lineno),
            abs(c.lineno - target_lineno),
        )
    )
    target_call = candidates[0]
    assert isinstance(target_call.func, ast.Attribute)

    old_locator_node = target_call.func.value
    patched_via_var_assign = False

    # 如果调用形式是 `btn = page.get_by_role(...); await btn.click()`，
    # 优先追踪并校验最近一次对 `btn` 的同源 Locator 赋值，避免后续 `.wait_for()` / `.click()` 仍指向旧选择器。
    if isinstance(old_locator_node, ast.Name):
        var_name = old_locator_node.id
        prior_assigns: list[ast.Assign] = []
        for stmt in ast.walk(fn_node):
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == var_name
                and getattr(stmt, "lineno", 10**9) < target_call.lineno
            ):
                prior_assigns.append(stmt)
        if prior_assigns:
            prior_assigns.sort(key=lambda s: s.lineno)
            last_assign = prior_assigns[-1]
            old_rhs_code = ast.unparse(last_assign.value)
            if old_rhs_code.startswith("page."):
                # 防过拟合检查：若旧定位器引用了业务参数，而新定位器丢失了该参数（写死了单次样本 ID），拒绝热修
                old_param_refs = _extract_loaded_names(last_assign.value) & business_params
                new_param_refs = _extract_loaded_names(new_loc_expr) & business_params
                dropped = old_param_refs - new_param_refs
                if dropped:
                    return (
                        None,
                        f"Refused overfitted hotfix: replacement locator dropped dynamic parameter(s) {sorted(dropped)}.",
                    )
                last_assign.value = copy.deepcopy(new_loc_expr)
                patched_via_var_assign = True

    if not patched_via_var_assign:
        old_param_refs = _extract_loaded_names(old_locator_node) & business_params
        new_param_refs = _extract_loaded_names(new_loc_expr) & business_params
        dropped = old_param_refs - new_param_refs
        if dropped:
            return (
                None,
                f"Refused overfitted hotfix: replacement locator dropped dynamic parameter(s) {sorted(dropped)}.",
            )
        target_call.func.value = copy.deepcopy(new_loc_expr)

    ast.fix_missing_locations(tree)
    patched_source = ast.unparse(tree)

    # 保持格式整洁，若安装了 black 则顺手规范化
    try:
        import black

        patched_source = black.format_str(patched_source, mode=black.FileMode()).strip()
    except Exception:
        patched_source = patched_source.strip()

    return patched_source, "AST locator hotfix succeeded."


class ProductionSelfHealer:
    """生产期单步自愈热修控制器：将运行期 Recovery 实时升级为 Verified 技能版本。"""

    def __init__(
        self,
        knowledge_base: Any,
        versioned_store: VersionedSkillStore | None = None,
        store_dir: str | None = None,
        enforce_quality_gates: bool = True,
    ) -> None:
        self.knowledge_base = knowledge_base
        self.versioned_store = versioned_store or VersionedSkillStore()
        self.store_dir = store_dir
        self.enforce_quality_gates = enforce_quality_gates
        self.events: list[HotfixEvent] = []

        # 若三态库尚未初始化而 knowledge_base 已有代码，先无损导入基线版本（v1）
        if not self.versioned_store.records and getattr(knowledge_base, "code", "").strip():
            self.versioned_store.import_knowledge_base(
                knowledge_base.code, getattr(knowledge_base, "metadata", None)
            )
            self._persist()

    def _persist(self) -> None:
        if not self.store_dir:
            return
        os.makedirs(self.store_dir, exist_ok=True)
        self.versioned_store.save(self.store_dir)
        with open(os.path.join(self.store_dir, "hotfix_events.json"), "w", encoding="utf-8") as f:
            json.dump([e.to_dict() for e in self.events], f, indent=2, ensure_ascii=False)

    def apply_recoveries(
        self,
        recovery_results: list[dict[str, Any]] | None,
        task_id: str = "",
        step: int = 0,
        disabled_function_names: list[str] | None = None,
    ) -> list[HotfixEvent]:
        """处理单步执行产生的 recovery_results，对成功救场的技能执行 AST 热修并晋升 Verified。"""
        if not recovery_results:
            return []

        step_events: list[HotfixEvent] = []
        seen_keys: set[tuple[str, int, str]] = set()

        # 按函数分组并从底部行号向上打补丁，避免同一函数内多处修复导致行号偏移
        grouped: list[tuple[str, int, str, str, str]] = []
        for rec in recovery_results:
            if not isinstance(rec, dict) or rec.get("outcome") != "success":
                continue
            debug = rec.get("debug") or {}
            fn_name = debug.get("error_function_name")
            if not fn_name or fn_name == "act":
                continue
            attempts = rec.get("attempts") or []
            if not attempts:
                continue
            final_attempt = attempts[-1]
            new_locator = (final_attempt.get("locator_code") or "").strip()
            if not new_locator or final_attempt.get("error"):
                continue
            offset_line = int(debug.get("error_function_offset_line", -1))
            action_name = str(rec.get("action_name", ""))
            dedup_key = (fn_name, offset_line, new_locator)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            fn_src_snapshot = debug.get("error_function_source") or ""
            src_lines = fn_src_snapshot.splitlines()
            old_line = (
                src_lines[offset_line].strip()
                if 0 <= offset_line < len(src_lines)
                else ""
            )
            grouped.append((fn_name, offset_line, action_name, new_locator, old_line))

        # 同一函数内按 offset_line 降序执行热修，确保行号稳定
        grouped.sort(key=lambda item: (item[0], -item[1]))

        for fn_name, offset_line, action_name, new_locator, old_line in grouped:
            fn_entry = next(
                (
                    f
                    for f in self.knowledge_base.get_functions(force_return_all=True)
                    if f["name"] == fn_name
                ),
                None,
            )
            if fn_entry is None:
                ev = HotfixEvent(
                    skill_name=fn_name,
                    applied=False,
                    reason=f"Skill '{fn_name}' not found in active KnowledgeBase.",
                    action_name=action_name,
                    offset_line=offset_line,
                    old_line=old_line,
                    new_locator=new_locator,
                    task_id=task_id,
                    step=step,
                )
                self.events.append(ev)
                step_events.append(ev)
                continue

            current_source = fn_entry["source"]
            patched_source, patch_msg = patch_locator_in_function_ast(
                fn_source=current_source,
                offset_line=offset_line,
                action_name=action_name,
                new_locator_code=new_locator,
            )
            if patched_source is None:
                ev = HotfixEvent(
                    skill_name=fn_name,
                    applied=False,
                    reason=patch_msg,
                    action_name=action_name,
                    offset_line=offset_line,
                    old_line=old_line,
                    new_locator=new_locator,
                    task_id=task_id,
                    step=step,
                )
                self.events.append(ev)
                step_events.append(ev)
                continue

            # 静态 AST 质量安检（保证热修后仍满足语法、参数覆盖与 return 回执规范）
            static_violations = check_code(
                patched_source,
                "import asyncio\n" + getattr(self.knowledge_base, "code", ""),
                enforce_quality_gates=self.enforce_quality_gates,
                run_type_check=False,
            )
            if static_violations and self.enforce_quality_gates:
                newly_introduced = static_violations
                if newly_introduced:
                    ev = HotfixEvent(
                        skill_name=fn_name,
                        applied=False,
                        reason=f"AST quality gate blocked hotfix: {newly_introduced[0]}",
                        action_name=action_name,
                        offset_line=offset_line,
                        old_line=old_line,
                        new_locator=new_locator,
                        task_id=task_id,
                        step=step,
                    )
                    self.events.append(ev)
                    step_events.append(ev)
                    continue

            ref = f"self_heal:{task_id or 'prod'}:step_{step}"
            prev_active = self.versioned_store.get_active_verified(fn_name)
            old_ver = prev_active.version if prev_active else None

            # 确保基线版本已在三态库里归档（支持随时回滚到 UI v1 版本）
            if fn_name not in self.versioned_store.records:
                base_sv = self.versioned_store.submit_draft(
                    fn_name, current_source, reference="pre_hotfix_baseline"
                )
                self.versioned_store.promote(fn_name, base_sv.version, reference="pre_hotfix_baseline")
                old_ver = base_sv.version

            draft_sv = self.versioned_store.submit_draft(
                fn_name,
                patched_source,
                reference=ref,
                note=f"AST hotfix ({action_name}): {old_line} -> {new_locator}",
            )
            self.versioned_store.promote(
                fn_name,
                draft_sv.version,
                gate_report={
                    "source": "production_self_heal_ast_hotfix",
                    "passed": True,
                    "decision": "promote",
                    "action_name": action_name,
                    "offset_line": offset_line,
                    "old_line": old_line,
                    "new_locator": new_locator,
                    "reason": f"Live DOM locator recovery succeeded and passed AST hotfix check ({task_id or 'prod'} step {step}).",
                },
                reference=ref,
            )

            # 立即热更新内存中的 KnowledgeBase，让同一批次的后续任务直接用上新版 Verified 技能！
            self.knowledge_base._apply(patched_source, ref)
            self.knowledge_base.increment_test_count(fn_name, ref)

            # 若 patches.py 在救场时把该函数加进了 disabled_function_names，热修成功后立刻解除禁用
            if disabled_function_names is not None:
                while fn_name in disabled_function_names:
                    disabled_function_names.remove(fn_name)

            ev = HotfixEvent(
                skill_name=fn_name,
                applied=True,
                reason=f"Hotfixed via AST (0 LLM tokens) and promoted v{old_ver} -> v{draft_sv.version}",
                action_name=action_name,
                offset_line=offset_line,
                old_line=old_line,
                new_locator=new_locator,
                old_version=old_ver,
                new_version=draft_sv.version,
                task_id=task_id,
                step=step,
            )
            self.events.append(ev)
            step_events.append(ev)

        if step_events:
            self._persist()

        return step_events
