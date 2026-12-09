"""
【文件导读 - 单任务执行主循环（Agent 的 ReAct / CodeGen 循环）】
无论是在“离线探索”还是“在线完成用户任务”，真正驱动浏览器一步步干活的循环都在这里！
核心流程（看 attempt_task() 函数）：
  1. 观察初始页面状态 states[0]
  2. 调用 create_skill_library_prompt() 从技能库里捞出与当前任务相关的历史 Skill
  3. 进入 for step in range(max_steps) 循环：
     - 调 agent.codegen_generate() 让 LLM 生成这一步要执行的 Python 代码（async def act(page)）
     - 调 agent.codegen_do() 在真实浏览器上执行这段代码
     - 等待页面加载完成，观察新状态 states[step+1]
     - 如果模型输出了 terminate_with_result，或者测试任务无错跑通，就提前结束循环。

建议阅读顺序：从 attempt_task() 开始读。代码格式清洗由共享工具在生成校验前完成。
"""
import ast
import asyncio
import json
import os
import re
import sys
from datetime import datetime
from typing import Optional

import nest_asyncio
from aioconsole import aprint
from playwright.async_api import async_playwright

from skillweaver.agent import (
    codegen_do,
    codegen_generate,
    codegen_trajectory_to_string,
    offload_large_action_result,
)
from skillweaver.create_skill_library_prompt import (
    create_skill_library_prompt,
    get_task_string,
)
from skillweaver.environment import Browser, State, make_browser
from skillweaver.evolution.self_healer import ProductionSelfHealer
from skillweaver.execution.fast_path import FastPathExecutor
from skillweaver.execution.working_memory import TaskWorkingMemory
from skillweaver.execution.skill_catalog import SkillCatalog
from skillweaver.execution.receipt import infer_task_required_capability
from skillweaver.exploration.loop_guard import LoopGuard
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase, load_knowledge_base
from skillweaver.lm import LM
from skillweaver.util.code_formatting import fix_code_formatting

nest_asyncio.apply()


def _is_function_called_in_act_function(code: str, function_name: str) -> bool:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == function_name:
                return True
    return False


def _matches_terminal_url(relative_url: str, patterns: list[str] | None) -> str | None:
    """判断当前相对 URL 是否命中外部评测/业务指定的终态路径（如 WebShop `/done`）。"""
    if not patterns:
        return None
    raw_url = (relative_url or "").strip()
    path_only = raw_url.split("?", 1)[0].split("#", 1)[0].rstrip("/") or "/"
    for pat in patterns:
        p = (pat or "").strip()
        if not p:
            continue
        if p.startswith("^"):
            if re.search(p, raw_url) or re.search(p, path_only):
                return p
        else:
            norm_p = p.rstrip("/") or "/"
            if path_only == norm_p or path_only.startswith(norm_p + "/"):
                return p
    return None




def _dump_action_json(path: str, action: dict, *, ensure_ascii: bool = False) -> None:
    """Safely serialize an action dict to JSON without ever crashing or truncating the file.

    Attempts strict `json.dumps` in memory first; if any nested object is non-JSON-serializable
    (e.g., an unawaited coroutine, set, or Playwright handle), records `serialization_warning`
    on the action dict and falls back to `default=repr` so the trajectory log always lands intact.
    """
    try:
        serialized = json.dumps(action, indent=2, ensure_ascii=ensure_ascii)
    except TypeError as exc:
        warning_msg = f"Non-JSON-serializable object converted with repr: {exc}"
        action["serialization_warning"] = warning_msg
        res = action.get("result")
        if isinstance(res, dict):
            warnings_list = res.get("warnings")
            if isinstance(warnings_list, list) and warning_msg not in warnings_list:
                warnings_list.append(warning_msg)
        serialized = json.dumps(
            action, indent=2, ensure_ascii=ensure_ascii, default=repr
        )
    with open(path, "w", encoding="utf-8") as f:
        f.write(serialized)


UNIQUE_FILENAME_COUNTER = 0
UNIQUE_FILENAME_COUNTER_LOCK = asyncio.Lock()


# ==============================================================================
# 【核心必读函数】单任务执行主循环（最多执行 max_steps 步）
# ==============================================================================
async def attempt_task(
    browser: Browser,
    lm: LM,
    task: dict,
    max_steps: int,
    knowledge_base: KnowledgeBase,
    store_dir: str,
    allow_recovery=False,  # 【注意】默认 False！生产模式 cli() 调用时居然没开运行期自愈
    as_reference_only=False,
    enable_retrieval_module_for_exploration=True,
    enable_explore_grounding: bool = False,
    enable_loop_guard: bool = False,
    retrieval_mode: str = "llm",
    retrieval_top_k: int = 3,
    self_healer: ProductionSelfHealer | None = None,
    task_id: str = "",
    enable_fast_path: bool = False,
    fast_path_min_prob: float = 0.70,
    safety_policy: str = "audit",
    enable_kv_cache_context: bool = True,
    terminal_url_patterns: list[str] | None = None,
    execution_mode: str = "codegen",
    retrieval_layer_routing: str | None = None,
):
    """让 Agent 在真实浏览器上一步步把任务做完（单任务执行主循环）。

    ============================ 大白话版 ============================
    一句话：给 Agent 一个任务，让它自己"看页面 -> 写代码 -> 执行 -> 再看页面"，
    最多折腾 max_steps 步，最后把整个过程（截图 + 动作）打包交回去。

    打个比方：Agent 是个被派去办事的实习生，本函数就是"带教流程"：
      1. 先拍张照（记录初始页面：截图 + 无障碍树 + URL）；
      2. 翻出公司手册（从技能库里挑出跟这次任务相关的历史技能，塞进提示词）；
      3. 然后进入"干一步、看一眼"的循环，最多 max_steps 轮：
         - 实习生看一眼当前页面，想清楚这步要干嘛，写一段 Python 代码；
         - 代码在真实浏览器里跑（点按钮、填表单、抓数据……）；
         - 等页面加载完，再拍张照，进入下一轮；
         - 什么时候停？三种情况：
           a) 实习生自己说"我干完了"（输出 terminate_with_result）；
           b) 是"考试"任务（test），且成功调用了待测函数、没报错、没触发纠错
              -> 提前收工，算考过；
           c) 步数用完了。
      4. 最后把整条轨迹（每步的截图、代码、执行结果）写成文件，并把
         (states, actions) 两个列表返回给调用方去判分/入库。

    为什么要"写代码"而不是直接点？因为代码能一次做多件事（比如"筛选 + 排序 +
    取前 5 个"），比一步步点更省步数，也更容易被蒸馏成可复用的技能函数。

    注意：本函数只负责"执行"，不负责"判成功"。成功与否由调用方
    （explore.py 里的 LLM 裁判 / 评测脚本）根据返回的轨迹来判断。

    Args:
        browser: 已启动的浏览器封装（提供 observe() 观察页面）。
        lm: 生成动作代码的 Agent 模型。
        task: 任务字典，type 为 test / explore / prod。
        max_steps: 最多执行多少步。
        knowledge_base: 技能库（本函数只读，不修改）。
        store_dir: 输出目录，保存每步的 action/state 与最终轨迹。
        allow_recovery: 代码执行出错时是否允许自动纠错重试。
        as_reference_only: 是否以源码形式展示技能（而非易读格式）。
        enable_retrieval_module_for_exploration: 探索时是否启用 LLM 检索技能。

    Returns:
        (states, actions)：每步的页面状态列表与动作列表，长度相差 1
        （初始状态 + 每步执行后的新状态）。
    ==================================================================
    """
    global UNIQUE_FILENAME_COUNTER
    if execution_mode not in {"codegen", "function_calling"}:
        raise ValueError(f"Unknown execution_mode: {execution_mode}")
    if retrieval_layer_routing not in {None, "flat", "two_tier"}:
        raise ValueError(f"Unknown retrieval_layer_routing: {retrieval_layer_routing}")
    if execution_mode == "function_calling" and as_reference_only:
        raise ValueError(
            "function_calling requires callable skills, not as_reference_only"
        )

    if not os.path.exists(store_dir):
        os.makedirs(store_dir)

    # Note: Knowledge base does not get modified.
    with open(f"{store_dir}/task.json", "w") as f:
        json.dump(task, f, indent=2)

    states: list[State] = []
    actions: list[dict] = []
    disabled_function_names: list[str] = []

    # 步骤 1：记录初始网页状态（000_state：截图 + A11y树 + URL）
    states.append(await browser.observe())
    states[0].save(store_dir, "000_state")

    loop_guard = LoopGuard(warn_after=2, abort_after=3) if enable_loop_guard else None
    if loop_guard is not None:
        loop_guard.reset_initial_state(
            states[0].relative_url, states[0].get_axtree_string()
        )
    pending_loop_warning: str | None = None

    # 步骤 2：在任务开始前，检索一次与当前任务相关的已有技能（后续多步都复用这份可见技能列表）
    task_string = get_task_string(task)
    visible_functions, visible_functions_string, visible_functions_reason = (
        await create_skill_library_prompt(  # 决定把技能库里的哪些函数展示给 Agent（技能检索路由器）
            task,
            knowledge_base,
            lm,
            as_reference_only,
            enable_retrieval_module_for_exploration,
            retrieval_mode=retrieval_mode,
            retrieval_top_k=retrieval_top_k,
            **(
                {"layer_routing": retrieval_layer_routing}
                if retrieval_layer_routing
                else {}
            ),
        )
    )
    # Two-tier retrieval ranks composites; FC must also expose the verified atomic
    # execution layer. Keep ranked retrieval results separate for FastPath Top-1.
    effective_layer_routing = retrieval_layer_routing or (
        "two_tier" if task["type"] == "prod" else "flat"
    )
    callable_functions = visible_functions
    if execution_mode == "function_calling" and effective_layer_routing == "two_tier":
        by_name = {function["name"]: function for function in visible_functions}
        for function in knowledge_base.get_functions(force_return_all=True):
            if function["layer"] == "atomic" and knowledge_base.is_tested(
                function["name"]
            ):
                by_name.setdefault(function["name"], function)
        callable_functions = list(by_name.values())

    from skillweaver.evolution.utility import active_trace
    trace = active_trace.get()
    if trace is not None:
        trace.expose(visible_functions)

    await aprint(
        f"🔍 Retrieved Task-Relevant Functions ({retrieval_mode}): "
        + ", ".join([function["name"] for function in visible_functions])
    )

    skill_catalog = SkillCatalog.from_knowledge_base(knowledge_base)
    if as_reference_only:
        memory_visible_names = set()
    elif execution_mode == "function_calling":
        memory_visible_names = {f["name"] for f in callable_functions}
    else:
        # CodeGen also sees atomic signature indices embedded in the reference text.
        memory_visible_names = {f["name"] for f in visible_functions}
        memory_visible_names.update(
            name for name in skill_catalog.profiles
            if re.search(r"\b" + re.escape(name) + r"\s*\(", visible_functions_string)
        )
    working_memory = TaskWorkingMemory(
        skill_catalog=skill_catalog,
        visible_skill_names=memory_visible_names,
        disabled_skill_names=disabled_function_names,
        required_capability=infer_task_required_capability(task_string, terminal_url_patterns),
        fallback_tool="execute_playwright_code" if execution_mode == "function_calling" and safety_policy == "audit" else None,
    )
    working_memory.set_initial_state(states[0].relative_url, states[0].get_axtree_string())


    with open(store_dir + "/relevant_function_prediction.json", "w") as f:
        json.dump(
            {
                "retrieval_mode": retrieval_mode,
                "skill_catalog": skill_catalog.to_dict(),
                "memory_visible_skill_names": sorted(memory_visible_names),
                "reasoning": visible_functions_reason,
                "retrieval_trace": knowledge_base.last_retrieval_trace,
                "functions_formatted": visible_functions_string,
                "functions": visible_functions,
                "effective_layer_routing": effective_layer_routing,
                "fc_callable_function_names": (
                    [f["name"] for f in callable_functions]
                    if execution_mode == "function_calling"
                    else []
                ),
            },
            f,
            indent=2,
        )

    # Phase 4A：快慢双路径（Fast Path：0 Vision Token 纯文本参数抽取 + Pydantic 校验 + 安全门控 + 1 步直出）
    if enable_fast_path and task.get("type") == "prod" and not as_reference_only:
        fp_executor = FastPathExecutor(
            min_rerank_prob=fast_path_min_prob,
            safety_policy=safety_policy,  # type: ignore[arg-type]
        )
        fp_res = await fp_executor.try_execute(
            browser=browser,
            lm=lm,
            task_string=task_string,
            knowledge_base=knowledge_base,
            visible_functions=visible_functions,
            retrieval_trace=knowledge_base.last_retrieval_trace,
            store_dir=store_dir,
            allow_recovery=allow_recovery,
            self_healer=self_healer,
            disabled_function_names=disabled_function_names,
            task_id=task_id,
            terminal_url_patterns=terminal_url_patterns,
            execution_mode=execution_mode,
        )
        with open(os.path.join(store_dir, "fast_path.json"), "w", encoding="utf-8") as f:
            json.dump(fp_res.to_dict(), f, indent=2, ensure_ascii=False)

        start_step = 0

        if fp_res.blocked_by_safety:
            fp_action: dict = {
                "step_by_step_reasoning": f"[FastPath SafetyGate] {fp_res.fallback_reason}",
                "python_code": fp_res.python_code,
                "terminate_with_result": fp_res.final_answer,
                "result": fp_res.execution_result
                or {
                    "output": None,
                    "exception": None,
                    "warnings": [],
                    "stdout": "",
                    "recovery_results": [],
                },
                "hotfix_events": fp_res.hotfix_events,
                "fast_path": True,
                "tool_calls": fp_res.tool_calls,
                "tool_results": fp_res.tool_results,
                "safety_decision": fp_res.safety_decision,
            }
            actions.append(fp_action)
            _dump_action_json(f"{store_dir}/000_action.json", fp_action)
            states.append(await browser.observe())
            states[-1].save(store_dir, "001_state")
            with open(f"{store_dir}/trajectory_pretty.txt", "w", encoding="utf-8") as f:
                f.write(codegen_trajectory_to_string(states, actions, only_initial=False, include_recoveries=True))
            return (states, actions)

        if fp_res.succeeded:
            try:
                await browser.active_page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            post_fp_state = await browser.observe()
            # 终态校验：若外部配置了 terminal_url_patterns（如 /done），必须命中终态才允许 FastPath 直接结束
            matched_fp_terminal = _matches_terminal_url(
                post_fp_state.relative_url, terminal_url_patterns
            )
            task_completed = (not terminal_url_patterns) or (matched_fp_terminal is not None)

            fp_exec_res = fp_res.execution_result or {
                "output": None,
                "exception": None,
                "warnings": [],
                "stdout": "",
                "recovery_results": [],
            }
            if task_completed:
                fp_action = {
                    "step_by_step_reasoning": (
                        f"[FastPath] Executed verified skill `{fp_res.skill_name}` "
                        f"(0 Vision Tokens, {fp_res.latency_ms}ms)."
                    ),
                    "python_code": fp_res.python_code,
                    "terminate_with_result": fp_res.final_answer,
                    "result": fp_exec_res,
                    "hotfix_events": fp_res.hotfix_events,
                    "fast_path": True,
                    "tool_calls": fp_res.tool_calls,
                    "tool_results": fp_res.tool_results,
                    "safety_decision": fp_res.safety_decision,
                }
                actions.append(fp_action)
                _dump_action_json(f"{store_dir}/000_action.json", fp_action)
                states.append(post_fp_state)
                states[-1].save(store_dir, "001_state")
                with open(f"{store_dir}/trajectory_pretty.txt", "w", encoding="utf-8") as f:
                    f.write(codegen_trajectory_to_string(states, actions, only_initial=False, include_recoveries=True))
                return (states, actions)

            # 技能执行成功但尚未抵达终态 URL：保留 FastPath 回执为 Step 0 观测，无缝接力给 SlowPath！
            offload_large_action_result(fp_exec_res, store_dir=store_dir, step=0)
            handoff_action: dict = {
                "step_by_step_reasoning": (
                    f"[FastPath -> SlowPath Handoff] Skill `{fp_res.skill_name}` succeeded "
                    f"but terminal URL {terminal_url_patterns} was not reached "
                    f"(current={post_fp_state.relative_url}); continuing via Slow Path."
                ),
                "python_code": fp_res.python_code,
                "terminate_with_result": "",
                "result": fp_exec_res,
                "hotfix_events": fp_res.hotfix_events,
                "fast_path": True,
                "tool_calls": fp_res.tool_calls,
                "tool_results": fp_res.tool_results,
                "safety_decision": fp_res.safety_decision,
            }
            working_memory.set_available_skills(memory_visible_names, disabled_function_names)
            wm_fp_update = working_memory.observe_action(
                step=0,
                action=handoff_action,
                relative_url=post_fp_state.relative_url,
                axtree_string=post_fp_state.get_axtree_string(),
                previous_relative_url=states[-1].relative_url,
                previous_axtree_string=states[-1].get_axtree_string(),
            )
            handoff_action["working_memory_snapshot"] = {
                "primary_skill": wm_fp_update.primary_skill,
                "receipt_class": wm_fp_update.receipt_class,
                "status_label": wm_fp_update.status_label,
                "failure_category": wm_fp_update.failure_category,
                "recommended_skills": wm_fp_update.recommended_skills,
                "recommendation_rejections": wm_fp_update.recommendation_rejections,
                "page_changed": wm_fp_update.page_changed,
                "active_cooldowns": wm_fp_update.active_cooldowns,
                "rl_features": working_memory.to_rl_features(
                    step=0, current_url=post_fp_state.relative_url
                ),
            }
            actions.append(handoff_action)
            _dump_action_json(f"{store_dir}/000_action.json", handoff_action)
            states.append(post_fp_state)
            states[-1].save(store_dir, "001_state")
            start_step = 1
            if wm_fp_update.escalation_warning:
                pending_loop_warning = wm_fp_update.escalation_warning
            await aprint(
                f"↩️ [FastPath -> SlowPath Handoff] `{fp_res.skill_name}` succeeded at "
                f"`{post_fp_state.relative_url}` (terminal {terminal_url_patterns} not reached); "
                "continuing from Step 1."
            )

        elif fp_res.attempted:
            await aprint(f"↩️ [FastPath -> SlowPath] {fp_res.fallback_reason}")
            # 若 FastPath 已操作过页面但失败降级，先观察最新页面状态：若已抵达终态 URL 直接早停，否则保留为 Step 0 接力 SlowPath
            if fp_res.execution_result is not None:
                post_fp_state = await browser.observe()
                matched_fp_terminal = _matches_terminal_url(
                    post_fp_state.relative_url, terminal_url_patterns
                )
                if matched_fp_terminal is not None:
                    fp_term_action: dict = {
                        "step_by_step_reasoning": (
                            f"[FastPath Terminal Early-Stop] Reached terminal URL "
                            f"`{post_fp_state.relative_url}` (matched `{matched_fp_terminal}`)."
                        ),
                        "python_code": fp_res.python_code,
                        "terminate_with_result": f"Reached terminal URL {post_fp_state.relative_url}",
                        "result": fp_res.execution_result,
                        "hotfix_events": fp_res.hotfix_events,
                        "fast_path": True,
                        "tool_calls": fp_res.tool_calls,
                        "tool_results": fp_res.tool_results,
                        "terminal_url_early_stop": {
                            "relative_url": post_fp_state.relative_url,
                            "matched_pattern": matched_fp_terminal,
                        },
                    }
                    actions.append(fp_term_action)
                    _dump_action_json(f"{store_dir}/000_action.json", fp_term_action)
                    states.append(post_fp_state)
                    states[-1].save(store_dir, "001_state")
                    with open(f"{store_dir}/trajectory_pretty.txt", "w", encoding="utf-8") as f:
                        f.write(
                            codegen_trajectory_to_string(
                                states, actions, only_initial=False, include_recoveries=True
                            )
                        )
                    await aprint(
                        f"🏁 [FastPath] Reached terminal URL `{post_fp_state.relative_url}`, early-stopping task."
                    )
                    return (states, actions)
                offload_large_action_result(fp_res.execution_result, store_dir=store_dir, step=0)
                handoff_action = {
                    "step_by_step_reasoning": (
                        f"[FastPath -> SlowPath Handoff] {fp_res.fallback_reason}"
                    ),
                    "python_code": fp_res.python_code,
                    "terminate_with_result": "",
                    "result": fp_res.execution_result,
                    "hotfix_events": fp_res.hotfix_events,
                    "fast_path": True,
                    "tool_calls": fp_res.tool_calls,
                    "tool_results": fp_res.tool_results,
                    "safety_decision": fp_res.safety_decision,
                }
                working_memory.set_available_skills(memory_visible_names, disabled_function_names)
                wm_fp_update = working_memory.observe_action(
                    step=0,
                    action=handoff_action,
                    relative_url=post_fp_state.relative_url,
                    axtree_string=post_fp_state.get_axtree_string(),
                    previous_relative_url=states[-1].relative_url,
                    previous_axtree_string=states[-1].get_axtree_string(),
                )
                handoff_action["working_memory_snapshot"] = {
                    "primary_skill": wm_fp_update.primary_skill,
                    "receipt_class": wm_fp_update.receipt_class,
                    "status_label": wm_fp_update.status_label,
                    "failure_category": wm_fp_update.failure_category,
                    "recommended_skills": wm_fp_update.recommended_skills,
                    "recommendation_rejections": wm_fp_update.recommendation_rejections,
                    "page_changed": wm_fp_update.page_changed,
                    "active_cooldowns": wm_fp_update.active_cooldowns,
                    "rl_features": working_memory.to_rl_features(
                        step=0, current_url=post_fp_state.relative_url
                    ),
                }
                actions.append(handoff_action)
                _dump_action_json(f"{store_dir}/000_action.json", handoff_action)
                states.append(post_fp_state)
                states[-1].save(store_dir, "001_state")
                start_step = 1
                if wm_fp_update.escalation_warning:
                    pending_loop_warning = wm_fp_update.escalation_warning
    else:
        start_step = 0

    # 步骤 3：进入 Agent 核心交互循环（每步：看现状 -> 写代码 -> 执行 -> 看结果）
    for step in range(start_step, max_steps):
        break_early = False

        await aprint(f"{datetime.now().isoformat()} Step {step}")

        # 3.1 让 LLM 生成本步动作：要么输出 python_code（操作浏览器），要么输出 terminate_with_result（结束并交答案）
        # Generate action.
        working_memory.set_available_skills(memory_visible_names, disabled_function_names)
        wm_prompt_block = working_memory.format_prompt_block()
        active_cooldowns = working_memory.active_cooldown_skills()
        if execution_mode == "function_calling":
            from skillweaver.agent import tool_calling_generate
            from skillweaver.execution.tool_dispatcher import ToolDispatcher

            dispatcher = ToolDispatcher(
                browser=browser,
                knowledge_base=knowledge_base,
                visible_functions=callable_functions,
                disabled_function_names=disabled_function_names,
                store_dir=store_dir,
                lm=lm,
                allow_recovery=allow_recovery,
                safety_policy=safety_policy,
                terminal_url_patterns=terminal_url_patterns,
                self_healer=self_healer,
                task_id=task_id,
                step=step,
                cooldown_skills=active_cooldowns,
            )
            if trace is not None and step == start_step:
                # Record the atomic tools actually offered to SlowPath, not just Top-K.
                trace.expose(
                    [
                        f
                        for f in callable_functions
                        if knowledge_base.is_tested(f["name"])
                        and f["name"] not in disabled_function_names
                    ]
                )
            action = await tool_calling_generate(
                lm,
                states,
                actions,
                task_string,
                dispatcher,
                loop_warning=pending_loop_warning,
                is_explore_task=task["type"] == "explore",
                working_memory_text=wm_prompt_block,
            )
        else:
            effective_disabled = list(
                dict.fromkeys([*disabled_function_names, *active_cooldowns.keys()])
            )
            action = await codegen_generate(
                lm,
                states,
                actions,
                knowledge_base,
                task_string,
                is_eval_task=task["type"] == "prod",
                visible_functions_string=visible_functions_string,
                disabled_function_names=effective_disabled,
                as_reference_only=as_reference_only,
                is_explore_task=(
                    task["type"] == "explore" and enable_explore_grounding
                ),
                loop_warning=pending_loop_warning,
                working_memory_text=wm_prompt_block,
                enable_kv_cache_context=enable_kv_cache_context,
            )

        if action["python_code"]:
            await aprint("⏳ Executing", step)
            await aprint("💭 Step-by-step reasoning:")
            await aprint(action["step_by_step_reasoning"])
            await aprint("🛠️ Generated code:")
            await aprint(action["python_code"])

            # now we make a __UNIQUE__ filename for the py_{step}.py
            async with UNIQUE_FILENAME_COUNTER_LOCK:
                suffix = UNIQUE_FILENAME_COUNTER
                UNIQUE_FILENAME_COUNTER += 1

            # 3.2 执行 codegen_generate 已经规范化并通过校验的同一份代码
            formatted_code = action["python_code"]
            action["formatted_code"] = formatted_code
            if not action.get("_tool_dispatched"):
                action["result"] = await codegen_do(
                    browser=browser,
                    knowledge_base=knowledge_base,
                    code=formatted_code,
                    filename=f"{store_dir}/py_{step}_{suffix}.py",
                    disabled_function_names=disabled_function_names,
                    allow_recovery=allow_recovery,
                    recovery_lm=lm,
                    as_reference_only=as_reference_only,
                    safety_policy=safety_policy,  # type: ignore[arg-type]
                )
            # Ingress-Time 外部落盘指针：超预算的大 stdout / output 写独立 JSON，供上下文裁剪引用
            offload_large_action_result(action["result"], store_dir=store_dir, step=step)
            # 检查本步执行期间是否触发了 patches.py 里的 Locator 异常恢复
            has_recovery_attempts = (
                # Has a recovery, this should be put into the knowledge base.
                action["result"]["recovery_results"] is not None
                and len(action["result"]["recovery_results"]) > 0
            )
            # Phase 3B：生产期单步自愈 + 零 Token AST 定点热修（将成功救场的新 Locator 实时写回三态技能库）
            if (
                self_healer is not None
                and has_recovery_attempts
                and not action.get("_tool_dispatched")
            ):
                hotfix_events = self_healer.apply_recoveries(
                    action["result"]["recovery_results"],
                    task_id=task_id,
                    step=step,
                    disabled_function_names=disabled_function_names,
                )
                action["hotfix_events"] = [h.to_dict() for h in hotfix_events]
                for h in hotfix_events:
                    if h.applied:
                        await aprint(
                            f"🩹 ProductionSelfHealer HOTFIXED {h.skill_name} "
                            f"v{h.old_version} -> v{h.new_version}: {h.new_locator}"
                        )
                    else:
                        await aprint(
                            f"⚠️ ProductionSelfHealer skipped hotfix for {h.skill_name}: {h.reason}"
                        )
            # 如果是 test 模式，且成功调了目标函数、没报错也没触发恢复 -> 提前结束本轮
            if (
                task["type"] == "test"
                and action["result"]["exception"] is None
                and _is_function_called_in_act_function(
                    action["python_code"], task["function_name"]
                )
                and not has_recovery_attempts
            ):
                break_early = True
        else:
            assert (
                action["terminate_with_result"] != ""
            ), "Not a terminal action, but no code was provided."

        actions.append(action)
        _dump_action_json(f"{store_dir}/{step:03d}_action.json", action)

        # Give one retry, in case of redirections.
        try:
            await browser.active_page.wait_for_load_state("networkidle", timeout=10000)
            await browser.active_page.wait_for_load_state("load")
        except Exception as e:
            pass
        states.append(await browser.observe())

        states[-1].save(store_dir, f"{step+1:03d}_state")

        # 3 层 Working Memory 更新（自动追踪已试查询/已访商品 + 技能连续失败冷却 + RL 特征快照）
        working_memory.set_available_skills(memory_visible_names, disabled_function_names)
        wm_update = working_memory.observe_action(
            step=step,
            action=action,
            relative_url=states[-1].relative_url,
            axtree_string=states[-1].get_axtree_string(),
            previous_relative_url=states[-2].relative_url,
            previous_axtree_string=states[-2].get_axtree_string(),
        )
        action["working_memory_snapshot"] = {
            "primary_skill": wm_update.primary_skill,
            "receipt_class": wm_update.receipt_class,
            "status_label": wm_update.status_label,
            "failure_category": wm_update.failure_category,
            "recommended_skills": wm_update.recommended_skills,
            "recommendation_rejections": wm_update.recommendation_rejections,
            "page_changed": wm_update.page_changed,
            "active_cooldowns": wm_update.active_cooldowns,
            "newly_cooled_down": wm_update.newly_cooled_down,
            "rl_features": working_memory.to_rl_features(
                step=step, current_url=states[-1].relative_url
            ),
        }
        _dump_action_json(f"{store_dir}/{step:03d}_action.json", action)
        if wm_update.newly_cooled_down:
            await aprint(
                f"🧊 [WorkingMemory Cooldown] Cooling down {wm_update.newly_cooled_down} "
                f"after repeated `{wm_update.status_label}` receipts."
            )

        execution_exception = action.get("result", {}).get("exception")
        if execution_exception and execution_exception.get("type") == "SafetyPolicyBlocked":
            await aprint("🛑 Stopping task after SafetyGate blocked a skill call.")
            break

        if break_early:
            break

        if action["terminate_with_result"] != "":
            await aprint("Received `terminate` action.")
            break

        # 终态 URL 自动早停钩子（例如 WebShop 下单后抵达 `/done`，防止 Agent 误点返回继续空转烧 Token）
        matched_terminal = _matches_terminal_url(
            states[-1].relative_url, terminal_url_patterns
        )
        if matched_terminal is not None:
            action["terminal_url_early_stop"] = {
                "relative_url": states[-1].relative_url,
                "matched_pattern": matched_terminal,
            }
            _dump_action_json(f"{store_dir}/{step:03d}_action.json", action)
            await aprint(
                f"🏁 Reached terminal URL `{states[-1].relative_url}` "
                f"(matched `{matched_terminal}`), early-stopping task."
            )
            break

        # 无进展死循环检测（软警告纠偏 -> 硬熔断止损，融合语义失败连击信号）
        next_warning_parts: list[str] = []
        if wm_update.escalation_warning:
            next_warning_parts.append(wm_update.escalation_warning)
        if loop_guard is not None and action["python_code"]:
            had_exception = (
                "result" in action and action["result"].get("exception") is not None
            )
            decision = loop_guard.observe_step(
                step=step,
                action_code=action["python_code"],
                relative_url=states[-1].relative_url,
                axtree_string=states[-1].get_axtree_string(),
                had_exception=had_exception,
                semantic_failure_signature=wm_update.semantic_failure_signature,
                allow_unchanged_state=wm_update.void_return_allowed,
            )
            if decision.status == "warn" and decision.warning_message:
                next_warning_parts.append(decision.warning_message)
                await aprint(f"⚠️ {decision.warning_message}")
            elif decision.status == "abort":
                action["loop_guard_abort"] = decision.abort_reason
                _dump_action_json(f"{store_dir}/{step:03d}_action.json", action)
                await aprint(f"🛑 {decision.abort_reason}")
                break
        pending_loop_warning = (
            "\n\n".join(next_warning_parts) if next_warning_parts else None
        )

    if loop_guard is not None and loop_guard.events:
        with open(f"{store_dir}/loop_guard.json", "w") as f:
            json.dump(loop_guard.events, f, indent=2, ensure_ascii=False)

    if (
        working_memory.tried_queries
        or working_memory.visited_entities
        or working_memory.events
    ):
        with open(f"{store_dir}/working_memory.json", "w", encoding="utf-8") as f:
            json.dump(working_memory.to_dict(), f, indent=2, ensure_ascii=False)

    with open(f"{store_dir}/trajectory_pretty.txt", "w") as f:
        string = codegen_trajectory_to_string(
            states,
            actions,
            only_initial=False,
            include_recoveries=True,
        )
        f.write(string)

    return (states, actions)


def cli(
    start_url: str,
    task: str,
    agent_lm_name: str = os.getenv("DEFAULT_LM_NAME", "gpt-4o"),
    knowledge_base_path_prefix: Optional[str] = None,
    max_steps: int = 10,
    headless: bool = False,
    execution_mode: str = "codegen",
):
    """命令行入口：手动跑一个任务，看 Agent 能不能自己完成（调试/演示用）。

    ============================ 大白话版 ============================
    一句话：给 Agent 一个网址 + 一句话任务，让它自己去浏览器里把活干完，
    过程全部录下来存到 logs/ 目录，方便你回放看它到底干了啥。

    打个比方：这是"单次出勤"模式。你告诉实习生"去这个网站，把这件事办了"，
    然后：
      1. 先看地址是不是特殊暗号（比如 "__shopping__/cart"）：
         - 是 -> 说明要连本地 WebArena 容器，自动把容器拉起来、登录、把暗号
           替换成真实地址；
         - 不是 -> 就当普通网址用，不登录。
      2. 打开浏览器，把任务交给 attempt_task() 去一步步执行；
      3. 干完关浏览器，所有截图/代码/轨迹都留在 logs/时间戳_模型名/ 里。

    和 explore.py 的区别：
      - explore.py 是"长期自学"：跑很多轮，探索 + 测试 + 往技能库里写新技能；
      - 本函数是"单次出勤"：只跑一个任务，任务类型固定为 prod，
        技能库只读不写，跑完就结束。

    两个容易踩的坑（代码里已注释）：
      - shopping_admin 的首页是 /admin 而不是 /，要手动补上；
      - 环境变量 CONTAINER_SETUP=manual 时，不自己拉容器，而是直接用
        webarena_config 里配好的地址（适合容器已经在外面跑着的情况）。

    Args:
        start_url: 起始地址。可以是普通 URL，也可以是 "__站点名__/路径" 形式的暗号。
        task: 自然语言任务描述。
        agent_lm_name: 操作网页的 Agent 模型名。
        knowledge_base_path_prefix: 已有技能库路径前缀；None 表示空库。
        max_steps: 最多执行多少步。
        headless: 是否无头模式（不弹浏览器窗口）。
    ==================================================================
    """
    from contextlib import nullcontext

    from skillweaver.containerization.containers import containers
    from skillweaver.environment.patches import apply_patches
    from skillweaver.evaluation.webarena_config import SITES
    from skillweaver.evaluation.webarena_login import login_subprocess

    # required to be able to use JSON schema
    lm = LM(agent_lm_name)

    # 技能库：没指定就从空库开始；指定了就加载，并关闭"隐藏未验证技能"的过滤
    if knowledge_base_path_prefix is None:
        knowledge_base = KnowledgeBase()
    else:
        knowledge_base = load_knowledge_base(knowledge_base_path_prefix)
        knowledge_base.hide_unverified = False

    # 日志目录：logs/时间戳_模型名/，每次运行一个独立目录
    log_dir = os.path.join(
        "logs", datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_" + agent_lm_name
    )

    # 解析起始地址里的"暗号"：__shopping__/cart -> setup_site="shopping", start_url="/cart"
    setup_site: str | None = None
    for site in SITES:
        start_string = f"__{site}__"
        if start_url.startswith(start_string):
            setup_site = site.lower()
            start_url = start_url[len(start_string) :]
            break

    apply_patches()

    async def impl():
        nonlocal start_url

        # CONTAINER_SETUP=manual 表示容器由外部自己管，这里不再拉起
        use_manual_containers = os.getenv("CONTAINER_SETUP", "auto").lower() == "manual"
        async with (
            containers([setup_site])
            if setup_site is not None and not use_manual_containers
            else nullcontext({})
        ) as container_hostnames:
            if setup_site is not None:
                if not use_manual_containers:
                    # Updates the process-level configuration for hostname resolution.
                    # 把容器实际地址写回全局 SITES 配置，后续代码才能拼出正确 URL
                    SITES.update(
                        {
                            k.upper(): "http://" + v
                            for k, v in container_hostnames.items()
                        }
                    )
                    # shopping_admin start page is '/admin', not '/'.
                    if "shopping_admin" in container_hostnames:
                        SITES["SHOPPING_ADMIN"] = SITES["SHOPPING_ADMIN"] + "/admin"
                else:
                    # 手动模式：直接用配置文件里已有的地址
                    container_hostnames = {setup_site: SITES[setup_site.upper()]}

                # 登录并拿到 storage_state 文件，后续浏览器带着它启动即为已登录
                storage_state_file = login_subprocess(container_hostnames)

                # Replace the start_url with the container hostname.
                # 把暗号替换成真实地址：/cart -> http://容器地址/cart
                start_url = SITES[setup_site.upper()] + start_url
                print("Start URL:", start_url)
            else:
                # 普通网址：不登录
                storage_state_file = None

            async with async_playwright() as p:
                os.makedirs(log_dir, exist_ok=True)
                browser = await make_browser(
                    p,
                    start_url,
                    headless=headless,
                    storage_state=storage_state_file,
                )
                # 任务类型固定为 prod：只执行、不往技能库里写东西
                await attempt_task(
                    browser,
                    lm,
                    {"type": "prod", "task": task},
                    max_steps=max_steps,
                    knowledge_base=knowledge_base,
                    store_dir=log_dir,
                    execution_mode=execution_mode,
                )
                await browser.close()
        try:
            await lm.client.close()
        except Exception:
            pass

    exit_code = 0
    try:
        asyncio.run(impl())
    except Exception:
        exit_code = 1
        raise
    finally:
        # 避免 Playwright / ONNX / httpx 残留后台线程导致 CLI 退出时挂起
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exit_code)


if __name__ == "__main__":
    import sys
    import traceback
    import typer

    try:
        typer.run(cli)
    except SystemExit as exc:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exc.code if isinstance(exc.code, int) else 0)
    except Exception:
        traceback.print_exc()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)
