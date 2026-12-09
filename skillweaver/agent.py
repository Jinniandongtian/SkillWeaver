"""
【文件导读 - LLM 代码生成与动态执行引擎】
attempt_task.py 每一步只做两件事：
  1. 调本文件的 codegen_generate()：拼 Prompt（当前页面 A11y 树 + 高清截图 + 历史动作 + 可用技能）让 LLM 写一段 Python 代码
  2. 调本文件的 codegen_do()：把“整个技能库代码 + 本步生成的 act(page)”拼进一个临时 .py 文件，动态 import 并执行！

建议阅读顺序：直接跳过前面 1~198 行的字符串格式化函数，从 _create_codegen_prompt() -> codegen_generate() -> codegen_do() 顺序往下读。
"""
import ast
import datetime
import inspect
import importlib.util
import io
import json
import os
import traceback
from functools import wraps
from typing import TYPE_CHECKING, Any, TypedDict

from aioconsole import aprint

from skillweaver.environment import Browser, State
from skillweaver.environment.patches import (
    EXCEPTION_HANDLERS,
    EXECUTION_CONTEXT,
    RecoveryResult,
    create_locator_error_wrapper,
)
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.knowledge_base.type_checking import find_type_errors
from skillweaver.lm import LM
from skillweaver.sanity_check_code import sanity_check_codegen_code
from skillweaver.templates import codegen_templ
from skillweaver.util import J
from skillweaver.util.code_formatting import fix_code_formatting
from skillweaver.util.deep_await import (
    close_unawaited_coroutines,
    deep_await,
    find_unawaited_coroutines,
)

if TYPE_CHECKING:
    from skillweaver.execution.safety_gate import SafetyDecision, SafetyPolicy


def annotate_source_with_recoveries(
    function_source: str, recoveries: list[dict]
) -> str:
    source_lines = function_source.split("\n")
    for recovery in recoveries:
        line = recovery["debug"]["error_function_offset_line"]
        locator = recovery["attempts"][-1]["locator_code"]
        # 修复原版 IndexError：offset_line 来自 formatted_code，若与原始代码行数略有差异则安全越界保护
        if 0 <= line < len(source_lines):
            source_lines[
                line
            ] += f" # RECOVERY. Locator should be replaced with (*exact string*): {locator}"
        elif source_lines:
            source_lines[
                -1
            ] += f" # RECOVERY (line {line}). Locator should be replaced with (*exact string*): {locator}"
    return "\n".join(source_lines)


DEFAULT_MAX_OBS_CHARS = 2000
DEFAULT_MASK_HIGH_WATERMARK_CHARS = 6000
DEFAULT_MASK_EPOCH_STRIDE = 3
DEFAULT_MASK_KEEP_RECENT = 2

_STATUS_SUMMARY_KEYS = (
    "bought",
    "success",
    "ok",
    "status",
    "reason",
    "error",
    "asin",
    "selected_asin",
    "price",
    "purchased_count",
    "qualifying_count",
    "configured",
)


def offload_large_action_result(
    result: dict[str, Any],
    store_dir: str,
    step: int,
    max_obs_chars: int = DEFAULT_MAX_OBS_CHARS,
) -> str | None:
    """当单步 stdout 或 output 超过 Ingress 预算时，将完整原始负载落盘为独立 JSON 指针文件。"""
    if not isinstance(result, dict) or not store_dir:
        return None
    raw_stdout = result.get("stdout") or ""
    output_val = result.get("output")
    output_repr = repr(output_val) if output_val is not None else ""
    if len(raw_stdout) <= max_obs_chars and len(output_repr) <= max_obs_chars:
        return None

    os.makedirs(store_dir, exist_ok=True)
    rel_name = f"{step:03d}_full_output.json"
    full_path = os.path.abspath(os.path.join(store_dir, rel_name))
    payload = {
        "step": step,
        "stdout": raw_stdout,
        "output": output_val,
        "warnings": result.get("warnings") or [],
        "exception": result.get("exception"),
    }
    try:
        with open(full_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, default=repr)
    except Exception:
        return None
    result["offload_path"] = full_path
    return full_path


def _format_offload_pointer(offload_path: str | None) -> str:
    if not offload_path:
        return ""
    return (
        f"; full payload saved to {offload_path} "
        "(JSON keys: step, output, stdout; use data['output'])"
    )


def _compact_text_head_tail(
    text: str,
    max_chars: int = DEFAULT_MAX_OBS_CHARS,
    offload_path: str | None = None,
) -> str:
    if len(text) <= max_chars:
        return text
    pointer = _format_offload_pointer(offload_path)
    omitted_est = max(0, len(text) - max_chars)
    marker_tpl = f"\n... [truncated {{n}} chars{pointer}] ...\n"
    marker_reserve = len(marker_tpl.format(n=len(text)))
    avail = max(120, max_chars - marker_reserve)
    head_len = int(avail * 0.65)
    tail_len = max(40, avail - head_len)
    omitted = len(text) - head_len - tail_len
    marker = marker_tpl.format(n=max(omitted, omitted_est))
    return text[:head_len].rstrip() + marker + text[-tail_len:].lstrip()


def _compact_structured_value(
    value: Any,
    *,
    depth: int = 0,
    max_list_items: int = 5,
    max_dict_keys: int = 16,
) -> Any:
    """结构感知裁剪：保留关键标量状态字段，折叠冗长候选列表（如 screened / candidates）。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        str_cap = 240 if depth <= 1 else 100
        if len(value) <= str_cap:
            return value
        head = int(str_cap * 0.72)
        tail = max(16, str_cap - head - 7)
        return f"{value[:head]} ... {value[-tail:]}"
    if depth >= 3:
        s = repr(value)
        return s if len(s) <= 120 else s[:117] + "..."
    if isinstance(value, (list, tuple)):
        kept = [
            _compact_structured_value(
                item,
                depth=depth + 1,
                max_list_items=max_list_items,
                max_dict_keys=max_dict_keys,
            )
            for item in value[:max_list_items]
        ]
        if len(value) > max_list_items:
            kept.append(f"... (+{len(value) - max_list_items} more items omitted)")
        return kept
    if isinstance(value, dict):
        items = list(value.items())
        # 优先保留关键状态标量键，避免被长列表挤出
        priority = [(k, v) for k, v in items if str(k).lower() in _STATUS_SUMMARY_KEYS]
        rest = [(k, v) for k, v in items if str(k).lower() not in _STATUS_SUMMARY_KEYS]
        ordered = priority + rest
        out: dict[Any, Any] = {}
        for k, v in ordered[:max_dict_keys]:
            out[k] = _compact_structured_value(
                v,
                depth=depth + 1,
                max_list_items=max_list_items,
                max_dict_keys=max_dict_keys,
            )
        if len(ordered) > max_dict_keys:
            out["__omitted_keys__"] = f"+{len(ordered) - max_dict_keys} more keys omitted"
        return out
    s = repr(value)
    return s if len(s) <= 160 else s[:157] + "..."


def compact_output_for_prompt(
    output_val: Any,
    max_chars: int = DEFAULT_MAX_OBS_CHARS,
    offload_path: str | None = None,
) -> str:
    raw_repr = repr(output_val)
    if len(raw_repr) <= max_chars:
        return raw_repr
    compacted = _compact_structured_value(output_val)
    compacted_repr = repr(compacted)
    pointer = _format_offload_pointer(offload_path)
    note = f"\n[Compacted from {len(raw_repr)} chars{pointer}]"
    if len(compacted_repr) + len(note) <= max_chars:
        return compacted_repr + note
    return _compact_text_head_tail(
        compacted_repr,
        max_chars=max(200, max_chars - len(note)),
        offload_path=offload_path,
    ) + note


def build_masked_observation_summary(step_idx: int, action: dict) -> str:
    """生成 1 行确定性分代掩码摘要（保留错误信号、关键回执标量与落盘指针）。"""
    res = action.get("result") or {}
    exc = res.get("exception")
    raw_stdout = res.get("stdout") or ""
    output_val = res.get("output")
    output_repr = repr(output_val) if output_val is not None else ""
    offload_path = res.get("offload_path")

    status = f"exception({exc.get('type')})" if exc else "ok"
    detail_parts: list[str] = [f"status={status}"]

    if isinstance(output_val, dict):
        scalar_bits = []
        for k in _STATUS_SUMMARY_KEYS:
            if k in output_val and isinstance(
                output_val[k], (bool, int, float, str, type(None))
            ):
                val_s = repr(output_val[k])
                if len(val_s) > 48:
                    val_s = val_s[:45] + "...'"
                scalar_bits.append(f"{k}={val_s}")
        if scalar_bits:
            detail_parts.append("output=dict(" + ", ".join(scalar_bits[:6]) + ")")
        else:
            detail_parts.append(f"output=dict(keys={len(output_val)})")
    elif isinstance(output_val, list):
        detail_parts.append(f"output=list(len={len(output_val)})")
    elif output_val is not None:
        detail_parts.append(f"output={type(output_val).__name__}")

    raw_chars = max(len(raw_stdout), len(output_repr))
    if raw_chars > 0:
        detail_parts.append(f"raw_chars={raw_chars}")
    if offload_path:
        detail_parts.append(f"full_payload={offload_path} (JSON key: output)")
    else:
        detail_parts.append("omitted_to_save_context")

    return f"[Step {step_idx} Observation Masked] " + " | ".join(detail_parts)


def _is_stdout_duplicate_of_output(
    stdout_stripped: str, output_val: Any, output_repr: str
) -> bool:
    if not stdout_stripped or output_val is None:
        return False
    if stdout_stripped == output_repr.strip():
        return True
    if isinstance(output_val, str) and stdout_stripped == output_val.strip():
        return True
    if isinstance(output_val, (dict, list)) and stdout_stripped[0] in ("{", "["):
        try:
            return json.loads(stdout_stripped) == output_val
        except (ValueError, TypeError):
            return False
    return False


def codegen_action_to_string(
    action: dict,
    include_recoveries=False,
    include_action=True,
    max_obs_chars: int | None = None,
) -> str:
    if action["terminate_with_result"]:
        return (
            "<terminate_with_result>\n"
            + action["terminate_with_result"]
            + "\n</terminate_with_result>"
        )

    if include_recoveries and action["result"]["recovery_results"] is not None:
        recoveries = action["result"]["recovery_results"]
        action_recoveries = [
            recov
            for recov in recoveries
            if recov["debug"]["error_function_name"] == "act"
        ]
        successful_act_recoveries = [
            recov for recov in action_recoveries if recov["outcome"] == "success"
        ]
        knowledge_base_recoveries = [
            recov
            for recov in recoveries
            if recov["debug"]["error_function_name"] != "act"
        ]
        action_source = annotate_source_with_recoveries(
            action.get("formatted_code") or action["python_code"],
            successful_act_recoveries,
        )
    else:
        action_source = action["python_code"]
        successful_act_recoveries = []
        knowledge_base_recoveries = []

    parts: list[str] = []

    if include_action:
        parts.append(
            f"<reasoning>\n{action['step_by_step_reasoning']}\n</reasoning>\n\n"
            f"<code>\n{action_source}\n</code>"
        )
    elif successful_act_recoveries:
        # 多轮消息模式已在 assistant 轮发送过 reasoning/code；仅在 act 自身触发自愈时补充定位替换提示
        recov_lines = [
            f"- line {r['debug']['error_function_offset_line']}: replace locator with {r['attempts'][-1]['locator_code']}"
            for r in successful_act_recoveries
            if r.get("attempts")
        ]
        if recov_lines:
            parts.append(
                "<act_recovery>\n" + "\n".join(recov_lines) + "\n</act_recovery>"
            )

    raw_stdout = action["result"].get("stdout") or ""
    stdout_stripped = raw_stdout.strip()
    output_val = action["result"].get("output")
    output_repr = repr(output_val) if output_val is not None else ""
    offload_path = action["result"].get("offload_path")

    stdout_dup = _is_stdout_duplicate_of_output(stdout_stripped, output_val, output_repr)
    result_embedded_in_stdout = (
        not stdout_dup
        and bool(stdout_stripped)
        and len(output_repr) >= 200
        and output_repr in raw_stdout
    )

    if raw_stdout and not stdout_dup:
        rendered_stdout = (
            _compact_text_head_tail(
                raw_stdout, max_chars=max_obs_chars, offload_path=offload_path
            )
            if max_obs_chars is not None
            else raw_stdout
        )
        parts.append(f"<stdout>\n{rendered_stdout}\n</stdout>")

    if output_val is not None and not result_embedded_in_stdout:
        rendered_output = (
            compact_output_for_prompt(
                output_val, max_chars=max_obs_chars, offload_path=offload_path
            )
            if max_obs_chars is not None
            else output_repr
        )
        parts.append(f"<result>\n{rendered_output}\n</result>")

    if "warnings" in action["result"] and action["result"]["warnings"]:
        warnings_str = "\n".join(" - " + warn for warn in action["result"]["warnings"])
        parts.append(f"<warnings>\n{warnings_str}\n</warnings>")

    if len(knowledge_base_recoveries) > 0:
        recovery_results = action["result"]["recovery_results"]
        recovery_annotated_sources: dict[str, str] = {}

        # group by function name
        function_names = set(
            recov["debug"]["error_function_name"]
            for recov in recovery_results
            if recov["outcome"] == "success"
        )
        for name in function_names:
            relevant_recoveries = [
                recov
                for recov in recovery_results
                if recov["debug"]["error_function_name"] == name
                and recov["outcome"] == "success"
            ]
            fn_source = relevant_recoveries[0]["debug"]["error_function_source"]
            recovery_annotated_sources[name] = annotate_source_with_recoveries(
                fn_source, relevant_recoveries
            )

        recov_block = (
            f"We found a bug in one of the APIs, and were able to make the following "
            f"{'recovery' if len(recovery_annotated_sources) == 1 else 'recoveries'}. "
            f"For each RECOVERY comment, follow the instructions."
        )
        for (
            fn_name,
            recovery_annotated_source,
        ) in recovery_annotated_sources.items():
            if fn_name == "act":
                continue

            recov_block += f"\n<recovery>\n{recovery_annotated_source}\n</recovery>"
        parts.append(recov_block)

    if action["result"]["exception"]:
        maybe_truncated_msg = "\n".join(
            str(next(iter(action["result"]["exception"]["args"]), "")).split("\n")[:5]
        )
        parts.append(
            f"<exception>\n{repr(action['result']['exception']['type'])}: {maybe_truncated_msg}\n</exception>"
        )

    return "\n\n".join(parts).strip()


def state_to_string(state: State, include_axtree=True) -> str:
    return (
        f"URL: {state.relative_url}\nTitle: {state.title}"
        + f"\n\n{state.get_axtree_string()}"
        if include_axtree
        else ""
    )


def codegen_trajectory_to_string(
    states: list[State],
    actions: list[dict],
    only_initial=True,
    include_recoveries=False,
) -> str:
    trajectory_string = f"<state 0>\n{state_to_string(states[0])}\n</state 0>\n\n"

    for i in range(len(actions)):
        trajectory_string += (
            codegen_action_to_string(actions[i], include_recoveries=include_recoveries)
            + "\n\n---\n\n"
        )

        if not only_initial:
            trajectory_string += f"<state {i+1}>\n{state_to_string(states[i + 1], include_axtree=not only_initial)}\n</state {i+1}>\n\n"

    return trajectory_string


def codegen_trajectory_from_folder(folder: str, weak=False):
    states: list[State] = []
    actions: list[dict] = []
    i = 0
    while os.path.exists(f"{folder}/{i:03d}_action.json"):
        states.append(State.load(folder, f"{i:03d}_state", weak=weak))
        with open(f"{folder}/{i:03d}_action.json") as f:
            actions.append(json.load(f))

        i += 1

    states.append(State.load(folder, f"{i:03d}_state"))

    return (states, actions)


# 【核心函数 1】组装每一步发给大模型的 Prompt
# 【痛点提示】每一步都会把“历史所有动作 + 当前完整 A11y 树 + 高清截图”重新拼成一条巨大的 user message，
# 既破坏 Prefix KV-Cache，又在命中已有 Verified Skill 时白白消耗大量 Vision Token（没有快慢双路径）。
def _create_codegen_prompt(
    lm: LM,
    states: list[State],
    actions: list[dict],
    task: str,
    disabled_function_names: list[str],
    visible_functions_string: str,
    is_eval_task: bool,
    as_reference_only: bool,
    errors: str | None = None,
    previous_attempt_code: str | None = None,
    is_explore_task: bool = False,
    loop_warning: str | None = None,
    working_memory_text: str | None = None,
):
    """组装"这一步该干什么"的提示词，发给 LLM 让它写 act(page) 代码。

    ============================ 大白话版 ============================
    一句话：把"任务 + 当前页面长什么样 + 之前干过什么 + 有哪些现成技能"
    打包成一封信，连同当前截图一起寄给 LLM，问它"下一步写什么代码"。

    打个比方：这是给实习生递的"工作简报"，里面装了五样东西：
      1. 任务是什么（task）；
      2. 现在人在哪、页面叫什么（url + title）；
      3. 页面结构长什么样（无障碍树 ax_tree，相当于页面的"骨架图"）；
      4. 之前已经做过哪些动作（previous_actions，避免重复劳动）；
      5. 手上有哪些现成工具（技能库函数列表 visible_functions_string）。

    另外还有两个"补丁"：
      - 黑名单：某些函数被禁用了（比如刚失败过的），要明确告诉它别用；
      - 纠错：如果上一次生成的代码有错，把"上次的代码 + 报错信息"附上，
        让它照着改（这就是 codegen_generate 里最多重试 5 次的机制）。

    最后返回的是标准的 chat 消息格式：一条 system（人设）+ 一条 user
    （文字简报 + 当前截图）。截图是必须的，因为有些信息无障碍树里看不出来。

    ⚠️ 性能隐患（见函数上方注释）：每一步都把"全部历史动作 + 完整无障碍树 +
    高清截图"重新拼一遍，既破坏 KV-Cache，又白白烧 Vision Token。

    Args:
        lm: 模型对象，用来把截图转成消息里的图片片段。
        states: 历史页面状态列表，取最后一个作为"当前状态"。
        actions: 已执行的动作列表，用来拼 previous_actions。
        task: 任务描述。
        disabled_function_names: 本步禁用的函数名，会追加到提示词里。
        visible_functions_string: 可见技能函数的文本描述。
        is_eval_task: 是否评测任务（会追加"答案要精确"的额外要求）。
        as_reference_only: True 时技能只能参考不能调用。
        errors: 上次生成的代码的报错信息；非 None 时必须同时给 previous_attempt_code。
        previous_attempt_code: 上次生成的代码，用于纠错。

    Returns:
        OpenAI 格式的消息列表：[system 消息, user 消息(文字 + 截图)]。
    ==================================================================
    """
    user_text_prompt = codegen_templ(
        # 当前页面的无障碍树：页面的"骨架图"，LLM 靠它定位按钮/输入框
        ax_tree=states[-1].get_axtree_string(),
        # 可见技能列表；若有被禁用的函数，追加一段黑名单说明
        procedural_knowledge=visible_functions_string
        + (
            (
                "\n\nNote: The following functions are hereby disabled:\n"
                + "\n".join(" - " + fn for fn in disabled_function_names)
            )
            if len(disabled_function_names) > 0
            else ""
        ),
        # 历史动作：用 --- 分隔，让 LLM 知道哪些事已经做过了（Ingress 裁剪防单步超大 stdout 爆窗）
        previous_actions="\n\n---\n\n".join(
            codegen_action_to_string(action, max_obs_chars=DEFAULT_MAX_OBS_CHARS)
            for action in actions
        ),
        task=task,
        title=states[-1].title,
        url=states[-1].url,
        # 第一步会额外要求 LLM 先做整体规划
        is_first_step=len(actions) == 0,
        is_eval_task=is_eval_task,
        as_reference_only=as_reference_only,
        is_explore_task=is_explore_task,
        loop_warning=loop_warning,
    )

    if working_memory_text:
        user_text_prompt += f"\n\n{working_memory_text}"

    # 纠错分支：把上次的代码和报错一起附上，让 LLM 照着改
    if errors is not None:
        assert (
            previous_attempt_code is not None
        ), "previous_attempt_code must be set if errors are provided"
        user_text_prompt += f"\n\nA previous attempt had some errors. Your previous code:\n\n<code>\n{previous_attempt_code}\n</code>\n\nErrors:\n\n<errors>\n{errors}\n</errors>\n\nPlease update your response to fix these errors."

    return [
        {
            "role": "system",
            # 人设：强调必须严格照无障碍树里的 role/name 来写选择器，否则会超时
            "content": "You interact with websites via Playwright scripting, written in Python. You reason step-by-step before returning code to execute your goal. You are very careful to follow the accessibility tree roles and names exactly, as incorrect roles will lead to timeout errors.",
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text_prompt},
                # 截图：补充无障碍树里看不到的视觉信息
                lm.image_url_content_piece(states[-1].screenshot),
            ],
        },
    ]


_CODEGEN_SYSTEM_PROMPT = (
    "You interact with websites via Playwright scripting, written in Python. "
    "You reason step-by-step before returning code to execute your goal. "
    "You are very careful to follow the accessibility tree roles and names exactly, "
    "as incorrect roles will lead to timeout errors."
)


def compute_epoch_mask_cutoff(
    outcome_lengths: list[int],
    *,
    high_watermark_chars: int | None = DEFAULT_MASK_HIGH_WATERMARK_CHARS,
    epoch_stride: int = DEFAULT_MASK_EPOCH_STRIDE,
    keep_recent: int = DEFAULT_MASK_KEEP_RECENT,
) -> int:
    """计算 High-Watermark 分代 Observation Masking 截断索引 `mask_before_idx`。

    返回 `k`，表示 `idx < k` 的旧步观测折叠为 1 行摘要，`idx >= k` 保持 Ingress 紧凑回执。
    通过将 `k` 向下量化到 `epoch_stride` 的整数倍，使 `k` 呈阶梯状单调递增，
    在每个代际窗口（连续 K 步）内历史前缀逐字节冻结不变，最大化 Prefix KV-Cache 命中率。
    """
    n = len(outcome_lengths)
    if high_watermark_chars is None or high_watermark_chars <= 0:
        return 0
    if epoch_stride <= 0 or n <= keep_recent:
        return 0
    if sum(outcome_lengths) <= high_watermark_chars:
        return 0
    max_maskable = n - keep_recent
    return (max_maskable // epoch_stride) * epoch_stride


def build_kv_cache_friendly_messages(
    lm: LM,
    states: list[State],
    actions: list[dict],
    task: str,
    disabled_function_names: list[str],
    visible_functions_string: str,
    is_eval_task: bool,
    as_reference_only: bool,
    errors: str | None = None,
    previous_attempt_code: str | None = None,
    is_explore_task: bool = False,
    loop_warning: str | None = None,
    working_memory_text: str | None = None,
    max_obs_chars: int | None = DEFAULT_MAX_OBS_CHARS,
    mask_high_watermark_chars: int | None = DEFAULT_MASK_HIGH_WATERMARK_CHARS,
    mask_epoch_stride: int = DEFAULT_MASK_EPOCH_STRIDE,
    mask_keep_recent: int = DEFAULT_MASK_KEEP_RECENT,
) -> list[dict]:
    """KV-Cache 友好的多轮追加式上下文构造器（Context Engineering）。

    设计原则：
      1. 严格冻结前缀：`messages[0]` (system) + `messages[1]` (任务说明 + 检索到的技能库定义)
         在整条轨迹的 Step 0..N 之间逐字节完全不变，最大化服务端 Prefix KV-Cache 命中率；
      2. Ingress-Time 结构化裁剪 + Append-only 历史轮次：单步大 stdout/output 在首次入历史前
         确定性裁剪至预算内并保留落盘指针；仅在总历史观测跨越 High-Watermark 时按固定代际步长
         `mask_epoch_stride` 批量折叠旧观测，兼顾长轨迹 Token 上界与 Prefix KV-Cache 命中率；
      3. 滑动视觉窗口：仅在最后一条当前观测消息附带最新 1 帧高清截图，杜绝 Vision Token 随步数膨胀。
    """
    mode_rules = []
    if is_eval_task:
        mode_rules.append(
            "Evaluation mode: Complete the task accurately and terminate with the exact requested answer or confirmation receipt."
        )
    if is_explore_task:
        mode_rules.append(
            "Exploration mode: You are practicing offline without a human user. NEVER ask the user for missing parameters; "
            "sample a concrete existing entity from the visible site, complete the end-to-end flow, and verify persistence."
        )
    if as_reference_only:
        mode_rules.append(
            "The functions below are provided as reference examples only; write Playwright actions directly in `async def act(page):`."
        )
    else:
        mode_rules.append(
            "If a retrieved skill below matches the task, prefer calling it directly inside `async def act(page):` and print/return its receipt. "
            "All listed skills below are ALREADY pre-imported in global scope — NEVER write `import <skill_name>` or `from skills import ...`."
        )

    frozen_prefix = (
        f"=== TASK ===\n{task}\n\n"
        f"=== EXECUTION POLICY ===\n"
        + "\n".join(f"- {r}" for r in mode_rules)
        + "\n- Wrap Playwright code inside a concise `async def act(page): ...` (do NOT import `playwright` or launch a browser; `page` is already provided), using Accessibility selectors (`page.get_by_role`, `page.get_by_text`, `page.get_by_label` — NEVER `.locator()`, `.query_selector()`, or `page.click()`), or set `terminate_with_result` when the task is fully verified."
        + "\n- Always `return` (or `print`) the receipt from skill calls inside `act(page)`, NEVER call `act(page)` recursively, and NEVER terminate with 'not found' before actually searching/interacting."
        + f"\n\n=== AVAILABLE SKILLS (FROZEN FOR THIS TASK) ===\n{visible_functions_string or '(No skills retrieved; use Playwright directly.)'}"
    )

    messages: list[dict] = [
        {"role": "system", "content": _CODEGEN_SYSTEM_PROMPT},
        {"role": "user", "content": frozen_prefix},
    ]

    # Step 2 (Ingress-Time 裁剪) + Step 3 (High-Watermark 分代 Observation Masking)
    compacted_outcomes = [
        codegen_action_to_string(
            act,
            include_recoveries=True,
            include_action=False,
            max_obs_chars=max_obs_chars,
        )
        or "(No stdout or return value.)"
        for act in actions
    ]
    mask_before_idx = compute_epoch_mask_cutoff(
        [len(s) for s in compacted_outcomes],
        high_watermark_chars=mask_high_watermark_chars,
        epoch_stride=mask_epoch_stride,
        keep_recent=mask_keep_recent,
    )

    # 追加历史步（保留每步 assistant 动作记录；早于 mask_before_idx 的旧步仅保留 1 行掩码摘要）
    for idx, act in enumerate(actions):
        assistant_payload = json.dumps(
            {
                "step_by_step_reasoning": act.get("step_by_step_reasoning", ""),
                "python_code": act.get("python_code", ""),
                "terminate_with_result": act.get("terminate_with_result", ""),
            },
            ensure_ascii=False,
        )
        messages.append({"role": "assistant", "content": assistant_payload})

        obs_after = states[idx + 1] if idx + 1 < len(states) else states[-1]
        if idx < mask_before_idx:
            user_content = (
                f"{build_masked_observation_summary(idx, act)}\n"
                f"[State After Step {idx}] URL: {obs_after.url} | Title: {obs_after.title}"
            )
        else:
            user_content = (
                f"[Step {idx} Execution Result]\n{compacted_outcomes[idx]}\n\n"
                f"[State After Step {idx}] URL: {obs_after.url} | Title: {obs_after.title}"
            )
        messages.append({"role": "user", "content": user_content})

    # 最新一步观测 + 单帧最新截图
    curr_state = states[-1]
    curr_sections = [
        f"=== CURRENT OBSERVATION (Step {len(actions)}) ===",
        f"URL: {curr_state.url}",
        f"Title: {curr_state.title}",
        f"\nAccessibility Tree:\n{curr_state.get_axtree_string()}",
    ]
    if disabled_function_names:
        curr_sections.append(
            "DISABLED FUNCTIONS (do NOT call these):\n"
            + "\n".join(f"- {fn}" for fn in disabled_function_names)
        )
    if working_memory_text:
        curr_sections.append(working_memory_text)
    if loop_warning:
        curr_sections.append(loop_warning)
    if errors is not None and previous_attempt_code is not None:
        curr_sections.append(
            f"Previous code attempt had errors:\n<code>\n{previous_attempt_code}\n</code>\n"
            f"<errors>\n{errors}\n</errors>\nFix these errors strictly."
        )

    curr_text = "\n\n".join(curr_sections)
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": curr_text},
                lm.image_url_content_piece(curr_state.screenshot),
            ],
        }
    )
    return messages


def _extract_kb_skill_names(
    knowledge_base: KnowledgeBase, as_reference_only: bool
) -> set[str]:
    """提取当前已注入全局作用域的 KB 技能函数名，用于清理模型误写的 `import <skill_name>`。"""
    if as_reference_only or not knowledge_base.code or not knowledge_base.code.strip():
        return set()
    try:
        tree = ast.parse(knowledge_base.code)
    except SyntaxError:
        return set()
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


# 【核心函数 2】调用 LLM 生成本步的 Python 代码（带最多 5 次静态纠错重试）
async def codegen_generate(
    lm: LM,
    states: list[State],
    actions: list[dict],
    knowledge_base: KnowledgeBase,
    task: str,
    is_eval_task: bool,
    visible_functions_string: str,
    disabled_function_names: list[str],
    as_reference_only=False,
    is_explore_task: bool = False,
    loop_warning: str | None = None,
    working_memory_text: str | None = None,
    enable_kv_cache_context: bool = True,
):
    errors: str | None = None
    previous_attempt_code: str | None = None
    max_attempts = 5
    for generation_attempt in range(
        max_attempts
    ):  # 最多重试 5 次，确保生成的代码语法合法、没调禁用函数
        if enable_kv_cache_context:
            prompt = build_kv_cache_friendly_messages(
                lm,
                states,
                actions,
                task,
                disabled_function_names,
                visible_functions_string,
                is_eval_task,
                as_reference_only,
                errors,
                previous_attempt_code,
                is_explore_task=is_explore_task,
                loop_warning=loop_warning,
                working_memory_text=working_memory_text,
            )
        else:
            prompt = _create_codegen_prompt(
                lm,
                states,
                actions,
                task,
                disabled_function_names,
                visible_functions_string,
                is_eval_task,
                as_reference_only,
                errors,
                previous_attempt_code,
                is_explore_task=is_explore_task,
                loop_warning=loop_warning,
                working_memory_text=working_memory_text,
            )

        response = await lm(
            prompt,
            json_schema=J.struct(
                step_by_step_reasoning=J.string(),
                python_code=J.string(),
                terminate_with_result=J.string(),
            ),
        )
        if not isinstance(response, dict):
            response = {}
        response["validation_failures"] = generation_attempt
        response["validation_attempts"] = generation_attempt + 1
        last_msg = prompt[-1]["content"]
        response["prompt"] = (
            last_msg[0]["text"] if isinstance(last_msg, list) else str(last_msg)
        )
        # 兼容 json_object 回退模式下模型省略空字符串或返回 null 的场景（避免 KeyError / None 误判）
        response["step_by_step_reasoning"] = str(response.get("step_by_step_reasoning") or "")
        response["python_code"] = str(response.get("python_code") or "")
        response["terminate_with_result"] = str(response.get("terminate_with_result") or "")

        if response["python_code"]:
            response["terminate_with_result"] = ""

            # Validate the exact normalized source that will be executed. Body-only
            # snippets need an act(page) wrapper before Pyright checks await/page.
            known_skill_names = _extract_kb_skill_names(
                knowledge_base, as_reference_only
            )
            response["python_code"] = fix_code_formatting(
                response["python_code"],
                known_skill_names=known_skill_names,
            )

            error_list = sanity_check_codegen_code(
                response["python_code"],
                disabled_function_names,
                knowledge_base,
                as_reference_only,
            )

            if len(error_list) == 0:
                break

            errors = "\n".join([" - " + error for error in error_list])
            previous_attempt_code = response["python_code"]

            await aprint("Errors found in code generation:\n", errors)

        elif response["terminate_with_result"] != "":
            break
        else:
            errors = "You did not provide any Python code, but you also did not provide a result for `terminate_with_result`. Please provide one or the other."
    else:
        raise RuntimeError(
            f"Code generation failed validation after {max_attempts} attempts. "
            f"Last errors:\n{errors or 'No valid action was produced.'}"
        )

    return response


class CodeExecutionException(TypedDict):
    type: str
    args: tuple[Any]
    traceback: str | None


class CodeExecutionOutcome(TypedDict):
    output: Any
    exception: CodeExecutionException | None
    warnings: list[str]
    stdout: str
    recovery_results: list[RecoveryResult] | None  # None if recovery is not enabled


# This variable is so that we can communicate information between the codegen_do function and the code that it runs.
vars = {}


class SafetyPolicyBlocked(PermissionError):
    def __init__(self, decision: "SafetyDecision") -> None:
        self.decision = decision
        super().__init__(
            f"SafetyGate blocked skill '{decision.skill_name}' under "
            f"{decision.policy} policy ({decision.action}); "
            f"arguments preview={decision.kwargs_preview}. "
            + "; ".join(decision.reasons)
        )


def _guard_skill_function(
    skill_name: str, skill_function: Any, safety_policy: "SafetyPolicy"
) -> Any:
    from skillweaver.execution.safety_gate import evaluate_safety_policy

    signature = inspect.signature(skill_function)

    def check_policy(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        bound_args = signature.bind_partial(*args, **kwargs)
        bound_args.apply_defaults()
        skill_kwargs = {
            name: value
            for name, value in bound_args.arguments.items()
            if name != "page"
        }
        decision = evaluate_safety_policy(
            skill_name=skill_name,
            docstring=inspect.getdoc(skill_function) or "",
            kwargs=skill_kwargs,
            policy=safety_policy,
        )
        if not decision.allowed:
            raise SafetyPolicyBlocked(decision)

    if inspect.iscoroutinefunction(skill_function):
        @wraps(skill_function)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            check_policy(args, kwargs)
            return await skill_function(*args, **kwargs)

        return guarded

    @wraps(skill_function)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        check_policy(args, kwargs)
        return skill_function(*args, **kwargs)

    return guarded


def _guard_knowledge_base_skills(
    module: Any, kb_code: str, safety_policy: "SafetyPolicy"
) -> None:
    if safety_policy == "audit" or not kb_code.strip():
        return

    tree = ast.parse(kb_code)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            skill_function = getattr(module, node.name, None)
            if callable(skill_function):
                setattr(
                    module,
                    node.name,
                    _guard_skill_function(node.name, skill_function, safety_policy),
                )


def _restricted_skill_action(code: str, kb: KnowledgeBase, disabled: list[str]) -> str | None:
    """Translate one literal verified-skill invocation into a trusted wrapper."""
    tree = ast.parse(code)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AsyncFunctionDef):
        return None
    statements = tree.body[0].body
    first = statements[0]
    if not isinstance(first, (ast.Assign, ast.Expr, ast.Return)):
        return None
    if isinstance(first, ast.Assign):
        if len(first.targets) != 1 or not isinstance(first.targets[0], ast.Name):
            return None
        name = first.targets[0].id
        tail = [ast.unparse(stmt) for stmt in statements[1:]]
        if tail not in ([], [f"return {name}"], [f"print({name})", f"return {name}"]):
            return None
    elif len(statements) != 1:
        return None
    if not isinstance(first.value, ast.Await) or not isinstance(first.value.value, ast.Call):
        return None
    call = first.value.value
    if not isinstance(call.func, ast.Name) or call.func.id in disabled or not kb.is_tested(call.func.id):
        return None
    if not call.args or not isinstance(call.args[0], ast.Name) or call.args[0].id != "page":
        return None
    if any(kw.arg is None for kw in call.keywords):
        return None
    try:
        for arg in [*call.args[1:], *(kw.value for kw in call.keywords)]:
            ast.literal_eval(arg)
    except (ValueError, TypeError):
        return None
    return f"async def act(page):\n    return await {ast.unparse(call)}"


def _contains_self_recursive_act_call(act_fn: ast.AsyncFunctionDef) -> bool:
    """检测 async def act(page) 函数体内是否错误地自递归调用了 act(...)。"""
    def _walk(node: ast.AST) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "act"
            ):
                return True
            if _walk(child):
                return True
        return False

    return _walk(act_fn)


def normalize_act_trailing_await_return(code: str) -> str:
    """若 async def act(page) 体内没有任何 return，且最后一条顶层语句是裸的 `await skill_fn(...)`，
    自动将其改写为 `return await skill_fn(...)`，避免小模型忘记 return 导致下一步丢失技能回执。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code

    act_fn = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "act"
        ),
        None,
    )
    if act_fn is None or not act_fn.body:
        return code

    def _has_return(node: ast.AST) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(child, ast.Return):
                return True
            if _has_return(child):
                return True
        return False

    if _has_return(act_fn):
        return code

    last_stmt = act_fn.body[-1]
    if (
        isinstance(last_stmt, ast.Expr)
        and isinstance(last_stmt.value, ast.Await)
        and isinstance(last_stmt.value.value, ast.Call)
        and isinstance(last_stmt.value.value.func, ast.Name)
    ):
        act_fn.body[-1] = ast.Return(value=last_stmt.value)
        ast.fix_missing_locations(tree)
        return ast.unparse(tree)
    return code


def validate_act_code_ast(code: str) -> tuple[bool, Exception | None, str | None]:
    """在动态落盘 import 执行前进行轻量 AST 预检，拦截语法/缩进错误、缺失 act(page) 定义及自递归调用。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        line_info = f" (line {exc.lineno})" if exc.lineno else ""
        return False, exc, f"{type(exc).__name__}{line_info}: {exc.msg}"

    act_fn = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "act"
        ),
        None,
    )
    if act_fn is None:
        return (
            False,
            SyntaxError("Missing top-level `async def act(page):` definition."),
            "SyntaxError: Missing top-level `async def act(page):` definition.",
        )
    if _contains_self_recursive_act_call(act_fn):
        msg = (
            "ValueError: Recursive call `act(...)` inside `async def act(page)` is forbidden; "
            "execute one step and return its result instead."
        )
        return False, ValueError(msg), msg
    return True, None, None


# ==============================================================================
# 【核心函数 3 - 顿悟点！】动态执行 LLM 生成的 act(page) 代码
# 原理：把“技能库里的全部 Python 函数 (kb_code)” + “本步生成的 act(page)”
# 拼成一个临时 .py 文件落盘 -> 动态 importlib.__import__ 加载 -> 调用 await module.act(page)
# ==============================================================================
async def codegen_do(
    browser: Browser,
    knowledge_base: KnowledgeBase,
    code: str,
    filename: str,
    disabled_function_names: list[str],
    allow_recovery: bool,
    recovery_lm: LM | None = None,
    as_reference_only=False,
    safety_policy: "SafetyPolicy" = "audit",
) -> CodeExecutionOutcome:
    """
    `code` parameter must be formatted as an "act" function
    """

    # 关键步骤 0：执行前 AST 语法/缩进预检（阻断坏代码污染 sys.path 或产生脏模块）
    ast_ok, ast_exc, ast_err_msg = validate_act_code_ast(code)
    if not ast_ok and ast_exc is not None:
        return {
            "output": None,
            "exception": {
                "type": type(ast_exc).__name__,
                "args": (ast_err_msg or str(ast_exc),),
                "traceback": f"AST pre-check rejected generated act(page) code:\n{ast_err_msg}",
            },
            "warnings": ["AST pre-check failed before dynamic execution."],
            "stdout": "",
            "recovery_results": [] if allow_recovery else None,
        }

    if safety_policy != "audit":
        restricted = None if as_reference_only else _restricted_skill_action(code, knowledge_base, disabled_function_names)
        if restricted is None:
            message = f"{safety_policy} requires a verified skill call with literal arguments."
            return {"output": None, "exception": {"type": "SafetyPolicyBlocked", "args": (message,),
                    "traceback": message}, "warnings": [], "stdout": "", "recovery_results": []}
        code = restricted
    else:
        code = normalize_act_trailing_await_return(code)

    page = browser.active_page
    stdout_capture = io.StringIO()
    recovery_results: list[RecoveryResult] = []

    def print_wrapper(*args, **kwargs):
        print(*args, **kwargs, file=stdout_capture)

    # 关键步骤 A：把技能库代码和当前 act(page) 拼成完整 Python 模块写入临时文件
    with open(filename, "w") as f:
        key = os.path.abspath(filename)
        vars[key] = [
            print_wrapper,  # 劫持 print，把 stdout 捕获下来喂给下一步 LLM
        ]
        kb_code = knowledge_base.code if not as_reference_only else ""
        module_code = f"""
import asyncio, re
from skillweaver.agent import vars

(print,) = vars[{repr(key)}]

{kb_code}

{code}""".strip()

        f.write(module_code)

    # 关键步骤 B：如果开启了运行期恢复（allow_recovery），在当前协程上下文挂载异常拦截器
    # 当 Playwright 的 Locator.click/fill 报错时，patches.py 会自动回调这里注册的 handler
    if allow_recovery:
        assert (
            recovery_lm is not None
        ), "recovery_lm must be non-None if allow_recovery is True"

        # source line 6 -> kb line 1 (包含 kb_code 最后一行，避免末行报错漏映)
        source_map = {l + 5: l for l in range(1, kb_code.count("\n") + 2)}
        contextvar_token = EXECUTION_CONTEXT.set(filename)
        EXCEPTION_HANDLERS[filename] = create_locator_error_wrapper(
            knowledge_base,
            source_map,
            recovery_results,
            recovery_lm,
            module_code,
            code,
            disabled_function_names,
            allow_act_function_recovery=True,
        )
    else:
        contextvar_token = None

    module_name = os.path.basename(filename)[:-3]

    warnings = []
    output = exception = traceback_ = None
    exception_type_override: str | None = None
    # 关键步骤 C：动态 import 刚才生成的临时 .py 文件，并真正驱动浏览器执行 act(page)
    # 【痛点提示】无沙盒隔离、无高危写操作（删除/改价/退款）拦截护栏
    try:
        spec = importlib.util.spec_from_file_location(module_name, filename)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _guard_knowledge_base_skills(module, kb_code, safety_policy)
        from skillweaver.evolution.utility import instrument_module
        instrument_module(module, {
            node.name for node in ast.parse(kb_code).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        })
        output = await module.act(page)

        awaits = []
        output = await deep_await(output, awaits)
        for await_path in awaits:
            warnings.append(
                f"Your function returned `retval`, and we needed to await `{await_path}`. Please await all coroutines that you return."
            )

        residual_coros = find_unawaited_coroutines(output)
        if residual_coros:
            close_unawaited_coroutines(output)
            output = None
            exception_type_override = "UnawaitedCoroutine"
            exception = RuntimeError(
                "Unawaited coroutine(s) remained in return value: "
                + ", ".join(residual_coros)
                + ". Always `await` async calls before returning."
            )
            traceback_ = str(exception)
            warnings.append(
                "Found unawaited coroutine(s) in return value (forgot 'await'): "
                + ", ".join(residual_coros)
            )

    except Exception as e:
        close_unawaited_coroutines(output)
        exception = e
        output = None
        traceback_ = traceback.format_exc()
    finally:
        vars.pop(key, None)
        if contextvar_token:
            EXECUTION_CONTEXT.reset(contextvar_token)
            del EXCEPTION_HANDLERS[filename]

    if exception is not None and not isinstance(exception, SafetyPolicyBlocked):
        with open("error.log", "a") as f:
            firstline = str(exception).partition("\n")[0]
            f.write(
                f"{datetime.datetime.now().isoformat()} Error in {filename}: {exception_type_override or type(exception).__name__}: {firstline}"
            )

    return {
        "output": output,
        "exception": (
            {
                "type": exception_type_override or type(exception).__name__,
                "args": exception.args,
                "traceback": traceback_,
            }
            if exception
            else None
        ),
        "warnings": warnings,
        "stdout": stdout_capture.getvalue(),
        # `recovery_results` will return a list of line numbers, etc.
        # we can avoid patching the same line multiple times in the same run (because this will only happen when we run a loop,
        # and we don't want to be stuck patching a lot)
        "recovery_results": recovery_results,
    }


def build_tool_calling_messages(
    lm,
    states,
    actions,
    task,
    disabled_function_names=None,
    loop_warning=None,
    is_explore_task=False,
    working_memory_text=None,
):
    """Frozen task prefix, paired OpenAI calls/results, bounded observations."""
    messages = [
        {
            "role": "system",
            "content": (
                "You control an existing browser using tools. Prefer retrieved Verified skills. "
                "Use run_skill_sequence for 2-4 grounded sequential calls without another observation. "
                "Inspect the page first if arguments depend on unseen UI. Use execute_playwright_code "
                "for unsupported actions, with accessibility selectors and async def act(page). "
                "Do not launch browsers or recurse into act. Stop after verified completion using terminate_task. "
                "Never replay a completed prefix of a failed batch. Tool errors are observations, not completion."
            ),
        },
        {
            "role": "user",
            "content": f"Task: {task}\n"
            + (
                "Offline exploration: choose concrete visible entities; never request human input."
                if is_explore_task
                else "Complete and verify the requested outcome."
            ),
        },
    ]
    observations = [
        codegen_action_to_string(
            a,
            include_recoveries=True,
            include_action=False,
            max_obs_chars=DEFAULT_MAX_OBS_CHARS,
        )
        or "(No output.)"
        for a in actions
    ]
    cutoff = compute_epoch_mask_cutoff([len(s) for s in observations])
    for i, action in enumerate(actions):
        calls = action.get("tool_calls") or []
        if calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": action.get("step_by_step_reasoning") or "",
                    "tool_calls": [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": c.get("raw_arguments")
                                or json.dumps(c.get("arguments"), ensure_ascii=False),
                            },
                        }
                        for c in calls
                    ],
                }
            )
            results = action.get("tool_results") or []
            for n, call in enumerate(calls):
                if i < cutoff:
                    content = build_masked_observation_summary(i, action)
                else:
                    result = (
                        results[n]
                        if n < len(results)
                        else {
                            "validation_error": "Missing dispatch receipt; execution not confirmed"
                        }
                    )
                    execution = result.get("execution_result") or {}
                    header = json.dumps({
                        "receipt_class": result.get("receipt_class"),
                        "validation_error": result.get("validation_error", ""),
                        "exception": execution.get("exception"),
                        "terminate_with_result": result.get("terminate_with_result", ""),
                    }, ensure_ascii=False, default=str)
                    # Keep failure/stop information ahead of potentially huge output.
                    # The saved action is the full audit record, including all batch steps.
                    payload = {"output": execution.get("output"), "stdout": execution.get("stdout", ""),
                               "warnings": execution.get("warnings", [])}
                    content = header + "\n" + compact_output_for_prompt(
                        payload, max_chars=max(200, DEFAULT_MAX_OBS_CHARS - len(header)),
                        offload_path=execution.get("offload_path"))

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": call["name"],
                        "content": content,
                    }
                )
        else:
            messages.append(
                {
                    "role": "assistant",
                    "content": action.get("python_code")
                    or action.get("terminate_with_result")
                    or "Previous FastPath attempt",
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        build_masked_observation_summary(i, action)
                        if i < cutoff
                        else observations[i]
                    ),
                }
            )
    state = states[-1]
    tail_parts = [
        f"Current URL: {state.url}\nTitle: {state.title}\nAccessibility Tree:\n{state.get_axtree_string()}",
        f"Disabled skills: {disabled_function_names or []}",
    ]
    if working_memory_text:
        tail_parts.append(working_memory_text)
    if loop_warning:
        tail_parts.append(loop_warning)
    content = "\n\n".join(tail_parts)
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": content},
                lm.image_url_content_piece(state.screenshot),
            ],
        }
    )
    return messages


async def tool_calling_generate(
    lm,
    states,
    actions,
    task,
    dispatcher,
    loop_warning=None,
    is_explore_task=False,
    working_memory_text=None,
):
    """Generate a real OpenAI tool call and return legacy-compatible audit fields."""
    from skillweaver.execution.tool_dispatcher import ToolDispatchResult, error_outcome

    display_disabled = list(
        dict.fromkeys([*(dispatcher.disabled or []), *getattr(dispatcher, "cooldown_skills", {}).keys()])
    )
    messages = build_tool_calling_messages(
        lm,
        states,
        actions,
        task,
        display_disabled,
        loop_warning,
        is_explore_task,
        working_memory_text=working_memory_text,
    )
    response = await lm(
        messages,
        tools=dispatcher.tools(),
        tool_choice="required",
        parallel_tool_calls=False,
        return_tool_calls_raw=True,
        key="tool_calling",
    )
    calls = response.get("tool_calls") or []
    if not calls:
        raise ValueError("Provider returned no required tool_calls")
    results = []
    for call in calls:
        if len(calls) > 1:
            # Never allow parallel skill side effects, even if a provider ignores the flag.
            reason = "Only one tool call per round is allowed; use run_skill_sequence for ordered calls. No calls executed."
            result = ToolDispatchResult(
                call["id"],
                call["name"],
                call.get("arguments"),
                execution_result=error_outcome(reason),
                validation_error=reason,
            )
        else:
            result = await dispatcher.dispatch(call)
        results.append(result.to_dict())
    single = results[0]
    return {
        "step_by_step_reasoning": response.get("content") or "",
        "python_code": (
            ""
            if single["terminate_with_result"]
            else single["equivalent_python_code"] or "# Tool rejected before execution"
        ),
        "terminate_with_result": single["terminate_with_result"],
        "result": single["execution_result"],
        "hotfix_events": single["execution_result"].get("hotfix_events", []),
        "tool_calls": calls,
        "tool_call": calls[0],
        "tool_results": results,
        "_tool_dispatched": True,
        "validation_failures": sum(bool(r["validation_error"]) for r in results),
        "validation_attempts": len(results),
    }
