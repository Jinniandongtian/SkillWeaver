"""快慢双路径执行引擎（Fast/Slow Dual-Path Execution）。

核心思想：
  当 Hybrid RAG + Cross-Encoder 以高置信度命中一个 `Verified` 技能时，无需每步拍摄高清截图
  + 拼装整棵 AXTree 消耗 10,000+ VLM Token，而是走 **Fast Path**：
    1. 纯文本（0 Vision Token, ~400~600 tok）参数抽取与单技能适用性判定；
    2. Pydantic v2 Schema 强校验（拦截缺参/错类型/越界值）；
    3. Safety Gate 风险评估与策略门控（`audit` / `dry_run` / `strict`）；
    4. 确定性调用 `codegen_do` 执行该 Skill（底层依然挂载 Stagehand 自愈 + 0-Token AST 热修）；
    5. 校验非空返回回执 → **1 步直接完结**！
  若任务为多技能复合、缺少必须先从页面读取的参数、或执行出现未恢复异常，则**无损自动降级到 Slow Path**。
"""

from __future__ import annotations

from skillweaver.knowledge_base.skill_card import build_skill_views

import ast
import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from aioconsole import aprint

from skillweaver.util.json_safe import dataclass_to_json_dict
from skillweaver.agent import codegen_do
from skillweaver.environment import Browser
from skillweaver.evolution.replay_gate import is_explicit_failure_receipt
from skillweaver.evolution.self_healer import ProductionSelfHealer
from skillweaver.execution.receipt import (
    capability_satisfies_task,
    classify_receipt,
    infer_skill_capability,
    infer_task_required_capability,
    is_fast_path_success_receipt,
)
from skillweaver.execution.safety_gate import (
    SafetyPolicy,
    evaluate_safety_policy,
    is_irreversible_commit_skill,
)
from skillweaver.execution.schema_guard import build_skill_json_schema, validate_skill_arguments
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.lm import LM
from skillweaver.util import J

ParamObservability = Literal["task_explicit", "page_affordance", "page_content_filter"]

# 需要依赖下游页面真实 UI 可供性（按钮/下拉菜单/枚举选项/精确标题/动态实体 ID）才能 Grounding 的参数
_UI_OPTION_PARAM_NAMES = frozenset(
    {
        # 通用动态选项 / 控件参数
        "options",
        "required_options",
        "required_options_by_title",
        "option",
        "selected_options",
        "variant",
        "variants",
        "dropdown",
        "tab",
        "tabs",
        # 电商/目录变体词
        "color",
        "size",
        "flavor",
        "scent",
        # 跨领域后台 / SaaS / 协同系统（GitLab / Jira / ServiceNow / CMS / Reddit 等）下游可供性枚举参数
        "assignee",
        "assignees",
        "reviewer",
        "reviewers",
        "label",
        "labels",
        "milestone",
        "priority",
        "severity",
        "status",
        "state",
        "role",
        "roles",
        "category",
        "categories",
        "tag",
        "tags",
        "department",
        "group",
        "team",
    }
)
_EXACT_CATALOG_TITLE_PARAMS = frozenset(
    {
        "product_title",
        "product_titles",
        "exact_title",
        "product_link",
        "product_links",
        "product_reference",
        "product_references",
        "item_title",
        "issue_title",
        "pr_title",
        "ticket_title",
        "post_title",
        "record_title",
    }
)
_DIRECT_ID_AFFORDANCE_PARAMS = frozenset(
    {
        "product_asin",
        "asin",
        "asins",
        "item_id",
        "product_id",
        "issue_id",
        "pr_id",
        "ticket_id",
        "order_id",
        "post_id",
        "record_id",
    }
)
_CONTENT_FILTER_PARAM_NAMES = frozenset(
    {
        "required_features",
        "required_features_by_title",
        "required_title_keyword",
        "excluded_terms",
        "exclude_title_keyword",
    }
)
_SEARCH_DISCOVERY_PARAM_NAMES = frozenset(
    {
        "query",
        "queries",
        "keyword",
        "keywords",
        "search",
        "search_term",
        "product_query",
        "filter",
        "filter_text",
        "category_name",
        "position",
        "max_pages",
        "max_candidates",
        "required_features",
        "required_title_keyword",
    }
)
_TASK_CONSTRAINT_HINT_RE = re.compile(
    r"(?:"
    r"\$\s*\d+|"
    r"\b(?:price|lower\s+than|under|budget|less\s+than|at\s+most|with\s+|feature|features|"
    r"gluten|waterproof|non[- ]?slip|rubber|cotton|leather|organic|wireless|bluetooth|"
    r"assigned\s+to|assignee|labeled?|tagged|milestone|priority|severity|status|role|category|dropdown|tab)\b"
    r")",
    re.IGNORECASE,
)
_TASK_VARIANT_HINT_RE = re.compile(
    r"\b("
    r"color|colour|size|flavor|flavour|scent|shade|style|finish|material|fit|width|length|"
    r"pack\s+of\s+\d+|\d+\s*[- ]?pack|\d+\s*(?:oz|ounce|ounces|ml|l|liter|litre|lb|lbs|kg|g|mg|ct|count|inch|inches|ft|gallon|quart)|"
    r"x-?small|small|medium|large|x-?large|xx-?large|xs|xl|xxl|"
    r"black|white|red|blue|green|yellow|pink|purple|orange|brown|grey|gray|beige|navy|silver|gold|ivory|teal|khaki|"
    r"assignee|reviewer|milestone|priority|severity|status|role|label|labels|category|dropdown|tab|"
    r"urgent|critical|blocker|p0|p1|p2|admin|moderator|maintainer|developer|archived|resolved|pending"
    r")\b",
    re.IGNORECASE,
)


def _strip_eval_boilerplate(task_string: str) -> str:
    """剔除评测包装器追加的通用流程后缀，避免误触发任务本体约束检测。"""
    text = task_string or ""
    for marker in (
        "Search for matching products,",
        "Once you click 'Buy Now'",
    ):
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx]
    return text.strip()


def _extract_param_names(fn_source: str) -> list[str]:
    try:
        tree = ast.parse(fn_source)
    except SyntaxError:
        return []
    fn = next(
        (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))),
        None,
    )
    if fn is None:
        return []
    params = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    return [p.arg for p in params if p.arg != "page"]


def classify_parameter_observability(fn_source: str) -> dict[str, ParamObservability]:
    """对技能参数按可观测性分级：
    - `page_affordance`：依赖下游页面真实 UI 按钮标签、精确目录标题或实体 ID；
    - `page_content_filter`：依赖下游详情页正文/Features 自由文本匹配；
    - `task_explicit`：可直接从用户任务文本确定。
    """
    tiers: dict[str, ParamObservability] = {}
    for name in _extract_param_names(fn_source):
        low = name.lower()
        if (
            low in _UI_OPTION_PARAM_NAMES
            or low in _EXACT_CATALOG_TITLE_PARAMS
            or low in _DIRECT_ID_AFFORDANCE_PARAMS
            or "option" in low
            or "variant" in low
        ):
            tiers[name] = "page_affordance"
        elif low in _CONTENT_FILTER_PARAM_NAMES or "feature" in low:
            tiers[name] = "page_content_filter"
        else:
            tiers[name] = "task_explicit"
    return tiers


def _has_non_empty_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return any(_has_non_empty_value(v) for v in value)
    if isinstance(value, dict):
        return any(_has_non_empty_value(v) for v in value.values())
    return True


def _id_value_grounded_in_task(value: Any, task_lower: str) -> bool:
    if isinstance(value, str):
        token = value.strip().lower()
        return bool(token) and token in task_lower
    if isinstance(value, (list, tuple, set)):
        vals = [v for v in value if isinstance(v, str) and v.strip()]
        return bool(vals) and all(v.strip().lower() in task_lower for v in vals)
    return False


@dataclass
class EpistemicGateDecision:
    allowed: bool
    is_irreversible_commit: bool
    commit_reasons: list[str] = field(default_factory=list)
    param_observability: dict[str, ParamObservability] = field(default_factory=dict)
    ungrounded_params: list[str] = field(default_factory=list)
    has_unobserved_ui_options: bool = False
    ungrounded_constraints: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_epistemic_commit_gate(
    skill_name: str,
    docstring: str,
    fn_source: str,
    task_string: str,
    extract: dict[str, Any],
    validated_args: dict[str, Any],
) -> EpistemicGateDecision:
    """参数可观测性分级 + 不可逆写操作确定性门控（FastPath Pre-Commit Gate）。

    核心原则：
      - 非不可逆技能（只读查询/审计、常规可逆写操作、`buy=False` 预配置）直接放行；
      - 不可逆终态提交（`buy_*` / `purchase_*` / `buy=True` / 删除 / 退款等）在 0-Vision 首页
        盲执行时，必须保证所有影响结果的 `page_affordance` 参数都已确定性 Grounding，否则强制降级 SlowPath。
    """
    param_tiers = classify_parameter_observability(fn_source)
    det_commit, commit_reasons = is_irreversible_commit_skill(
        skill_name, docstring=docstring, kwargs=validated_args
    )
    llm_commit = bool(extract.get("is_irreversible_commit", False))
    if llm_commit and not det_commit:
        commit_reasons.append("Extractor flagged skill invocation as an irreversible commit.")
    is_commit = det_commit or llm_commit

    has_unobserved_ui = bool(extract.get("has_unobserved_ui_options", False))
    raw_ungrounded = extract.get("ungrounded_constraints") or []
    ungrounded_constraints = [str(x).strip() for x in raw_ungrounded if str(x).strip()]

    if not is_commit:
        return EpistemicGateDecision(
            allowed=True,
            is_irreversible_commit=False,
            commit_reasons=[],
            param_observability=param_tiers,
            has_unobserved_ui_options=has_unobserved_ui,
            ungrounded_constraints=ungrounded_constraints,
            reasons=["Non-irreversible skill; eligible for text-only Fast Path."],
        )

    block_reasons: list[str] = []
    ungrounded_params: list[str] = []
    core_task = _strip_eval_boilerplate(task_string)
    core_task_lower = core_task.lower()
    task_has_variant_cues = bool(_TASK_VARIANT_HINT_RE.search(core_task))
    task_has_shopping_constraints = task_has_variant_cues or bool(
        _TASK_CONSTRAINT_HINT_RE.search(core_task)
    )
    is_catalog_search_buy = any(
        p.lower() in _SEARCH_DISCOVERY_PARAM_NAMES for p in param_tiers
    )
    has_ui_option_param = any(
        tier == "page_affordance"
        and p.lower() not in _DIRECT_ID_AFFORDANCE_PARAMS
        and p.lower() not in _EXACT_CATALOG_TITLE_PARAMS
        for p, tier in param_tiers.items()
    )

    # 规则 G1：提取器显式声明存在未观测 UI 选项或未 Grounding 约束
    if has_unobserved_ui:
        block_reasons.append(
            "Extractor reported unobserved downstream UI option/variant buttons."
        )
    if ungrounded_constraints:
        block_reasons.append(
            f"Unobserved/ungrounded task constraints: {ungrounded_constraints[:5]}."
        )

    # 规则 G3（无选项盲提交兜底）：搜索-提交类不可逆技能若连选项/筛选参数都没声明
    # （如 purchase_first_search_result(keyword, position) 或 delete_first_matching_issue(query)），
    # 在带属性/状态/规格/筛选约束的任务上严禁 FastPath 盲提交
    if is_catalog_search_buy and not has_ui_option_param and task_has_shopping_constraints:
        block_reasons.append(
            f"Irreversible search-and-commit skill '{skill_name}' exposes no UI option/attribute verification "
            "parameters to satisfy task constraints without inspecting the target page."
        )

    # 规则 G2：逐个审计 `page_affordance` 参数的确定性 Grounding 状态
    for pname, tier in param_tiers.items():
        if tier != "page_affordance":
            continue
        low = pname.lower()
        val = validated_args.get(pname)
        has_val = _has_non_empty_value(val)

        if low in _DIRECT_ID_AFFORDANCE_PARAMS:
            if not has_val or not _id_value_grounded_in_task(val, core_task_lower):
                ungrounded_params.append(pname)
                block_reasons.append(
                    f"Direct identifier param '{pname}'={val!r} is not verbatim in the task text."
                )
        elif low in _EXACT_CATALOG_TITLE_PARAMS:
            if has_val:
                ungrounded_params.append(pname)
                block_reasons.append(
                    f"Exact catalog title/link param '{pname}' requires observing live search listings before irreversible commit."
                )
        else:
            # UI 选项 / 变体按钮参数（如 required_options / options / required_options_by_title）
            if has_val:
                ungrounded_params.append(pname)
                block_reasons.append(
                    f"UI option param '{pname}'={val!r} guesses downstream button labels without inspecting the target item page."
                )
            elif is_catalog_search_buy or task_has_variant_cues:
                ungrounded_params.append(pname)
                block_reasons.append(
                    f"UI option param '{pname}' was left empty/None on an irreversible catalog purchase while variant buttons remain unobserved."
                )

    if block_reasons:
        return EpistemicGateDecision(
            allowed=False,
            is_irreversible_commit=True,
            commit_reasons=commit_reasons,
            param_observability=param_tiers,
            ungrounded_params=ungrounded_params,
            has_unobserved_ui_options=has_unobserved_ui,
            ungrounded_constraints=ungrounded_constraints,
            reasons=block_reasons,
        )

    return EpistemicGateDecision(
        allowed=True,
        is_irreversible_commit=True,
        commit_reasons=commit_reasons,
        param_observability=param_tiers,
        has_unobserved_ui_options=False,
        ungrounded_constraints=[],
        reasons=["All parameters for irreversible commit are explicitly grounded in task text."],
    )


def _is_meaningful_receipt(value: Any) -> bool:
    """FastPath 仅认明确声明成功的回执（拒绝 failure / incomplete / legacy_unknown / invalid）。"""
    if is_explicit_failure_receipt(value):
        return False
    return is_fast_path_success_receipt(value)


@dataclass
class FastPathResult:
    attempted: bool = False
    succeeded: bool = False
    blocked_by_safety: bool = False
    fallback_to_slow: bool = False
    fallback_reason: str = ""
    skill_name: str = ""
    skill_capability: str = ""
    receipt_outcome: str = ""
    rerank_prob: float | None = None
    validated_args: dict[str, Any] = field(default_factory=dict)
    safety_decision: dict[str, Any] | None = None
    epistemic_gate: dict[str, Any] | None = None
    python_code: str = ""
    execution_result: dict[str, Any] | None = None
    hotfix_events: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    final_answer: str = ""
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return dataclass_to_json_dict(self)


class FastPathExecutor:
    """高置信 Verified Skill 纯文本快路径执行器。"""

    def __init__(
        self,
        min_rerank_prob: float = 0.70,
        safety_policy: SafetyPolicy = "audit",
    ) -> None:
        self.min_rerank_prob = min_rerank_prob
        self.safety_policy: SafetyPolicy = safety_policy

    def select_candidate(
        self,
        visible_functions: list[dict[str, Any]],
        retrieval_trace: dict[str, Any] | None,
        knowledge_base: KnowledgeBase,
        disabled_function_names: list[str] | None = None,
    ) -> tuple[dict[str, Any] | None, float | None, str]:
        """判断当前检索结果是否满足进入 Fast Path 的前置条件。"""
        if not visible_functions:
            return None, None, "No visible skills retrieved."

        disabled = set(disabled_function_names or [])
        fn_meta_map = (knowledge_base.metadata or {}).get("functions", {})

        top_fn = visible_functions[0]
        top_name = top_fn["name"]
        if top_name in disabled:
            return None, None, f"Top skill '{top_name}' is disabled."

        # 必须为已验证技能（test_count > 0），未验证 Draft 绝不走快路径
        meta = fn_meta_map.get(top_name, {})
        if int(meta.get("test_count", 0)) <= 0:
            return None, None, f"Top skill '{top_name}' is unverified (Draft); routing to Slow Path."

        # 检查 Hybrid RAG / Rerank 置信度
        top_prob: float | None = None
        if isinstance(retrieval_trace, dict):
            cands = retrieval_trace.get("candidates") or []
            matched = next((c for c in cands if c.get("name") == top_name), None)
            if matched is not None and matched.get("rerank_prob") is not None:
                top_prob = float(matched["rerank_prob"])
                if top_prob < self.min_rerank_prob:
                    return (
                        None,
                        top_prob,
                        f"Top skill '{top_name}' rerank_prob={top_prob:.3f} < {self.min_rerank_prob:.2f}; routing to Slow Path.",
                    )

        return top_fn, top_prob, "Eligible for Fast Path."

    async def extract_args_text_only(
        self,
        lm: LM,
        task_string: str,
        fn: dict[str, Any],
        json_schema: dict[str, Any],
        previous_errors: list[str] | None = None,
        execution_mode: str = "codegen",
    ) -> dict[str, Any]:
        """0 Vision Token 纯文本参数抽取与单技能可闭环判定。"""
        doc = (fn.get("docstring") or "").strip()
        # 仅取 docstring 前 1200 字符，避免把长 usage log 塞爆快路径 Prompt
        doc_short = build_skill_views(fn["source"])[0]
        err_block = ""
        if previous_errors:
            err_block = (
                "\n\nPrevious parameter validation errors (fix these strictly, or set can_handle_in_one_call=false):\n- "
                + "\n- ".join(previous_errors)
            )

        param_tiers = classify_parameter_observability(fn["source"])
        skill_cap = infer_skill_capability(
            fn["name"], docstring=fn.get("docstring", ""), source=fn["source"]
        )
        affordance_params = [p for p, t in param_tiers.items() if t == "page_affordance"]
        affordance_hint = (
            f"Page-Affordance Parameters (require live downstream page inspection before irreversible commit): {affordance_params}\n\n"
            if affordance_params
            else ""
        )

        prompt = (
            f"User Task:\n{task_string}\n\n"
            f"Candidate Verified Skill: `{fn['name']}`\n"
            f"Skill Capability (verified statically): `{skill_cap}` "
            "(read/search/stage skills CANNOT finish purchase/submit/delete/commit tasks on their own)\n"
            f"Skill Documentation:\n{doc_short}\n\n"
            f"{affordance_hint}"
            f"Strict Parameter JSON Schema:\n{json.dumps(json_schema, indent=2, ensure_ascii=False)}\n"
            f"{err_block}\n\n"
            "DECISION RULES:\n"
            "1. Set `can_handle_in_one_call = true` ONLY IF this single skill alone fully completes the entire user task "
            "(its static capability covers the task's final goal) AND every outcome-critical parameter value (including optional option/variant/filter arguments) is explicitly "
            "grounded in the User Task without guessing unseen UI labels.\n"
            "2. Set `can_handle_in_one_call = false` (so we safely fall back to the full browser Slow Path) if:\n"
            "   - The Skill Capability is `read`, `search`, or `stage` while the User Task requires a final commit/purchase/submission/deletion;\n"
            "   - The skill executes an IRREVERSIBLE commit (e.g., purchase / checkout / delete / refund / merge / close / publish) AND any "
            "downstream UI control label (option/variant button, dropdown/select value, assignee, label, milestone, priority, status, role, category, tab) or exact "
            "record/listing title must be verified on a downstream page first;\n"
            "   - NEVER treat `None`/empty default for UI-affordance option/filter parameters (such as `required_options`, `options`, `status`, `label`, `assignee`, `priority`) as a 'safe default' when the task "
            "mentions selection constraints that may exist as interactive controls on the target page;\n"
            "   - The task requires reading an existing field from the website first (e.g., keeping an item's current price/discount or existing record field when not mentioned in the task);\n"
            "   - The task requires combining multiple different skills or conditional multi-page filtering;\n"
            "   - The task asks for a feature not supported by this skill (e.g., deleting a record or exporting CSV).\n"
            "3. Never guess or fabricate missing required values such as live prices, exact record/listing titles, UI control labels, or IDs not in the task.\n"
            "4. Accurately fill epistemic readiness fields:\n"
            "   - `is_irreversible_commit`: true if calling this skill triggers an irreversible action (purchase/checkout/delete/refund/merge/submit/etc.);\n"
            "   - `has_unobserved_ui_options`: true if the task requires selecting/matching downstream UI controls (buttons, dropdowns, radios, tabs, labels, assignees, variants) or exact titles not yet observed on the current page;\n"
            "   - `ungrounded_constraints`: list of task constraints whose exact UI label/value has not been observed yet (empty list [] if all constraints are directly grounded)."
        )

        if execution_mode == "function_calling":
            from skillweaver.knowledge_base.knowledge_base import (
                get_openai_chat_tool_param,
            )
            from skillweaver.execution.tool_dispatcher import (
                function_tool,
                object_schema,
            )

            tools = [
                get_openai_chat_tool_param(fn),
                function_tool(
                    "defer_to_slow_path",
                    "Defer if the single skill cannot fully complete the task with grounded arguments.",
                    object_schema({"reason": {"type": "string"}}, ["reason"]),
                ),
            ]
            fc_prompt = (
                f"User Task:\n{task_string}\n\nCandidate: {fn['name']}\n"
                f"Static capability: {skill_cap}\n{affordance_hint}{err_block}\n"
                "Call this skill only if it alone fully completes the task and ALL outcome-critical "
                "arguments (including optional selection/filter values) are grounded. "
                "Defer if an irreversible commit requires observing downstream UI labels, options, "
                "existing field values, titles or identifiers first; do not hide these constraints "
                "behind None/empty defaults. Defer if multiple skills or unsupported capabilities "
                "are needed. Put only the skill's actual parameters in its tool arguments."
            )
            response = await lm(
                [
                    {
                        "role": "system",
                        "content": "Select the skill only when it alone fully completes the task with grounded arguments. Otherwise call defer_to_slow_path. Never guess unseen UI values.",
                    },
                    {"role": "user", "content": fc_prompt},
                ],
                tools=tools,
                tool_choice="required",
                parallel_tool_calls=False,
                return_tool_calls_raw=True,
                key="fast_path_extract",
            )
            calls = response.get("tool_calls") or []
            self._last_tool_calls = calls
            if len(calls) != 1:
                return {
                    "can_handle_in_one_call": False,
                    "reason": "Expected exactly one FastPath tool call",
                }
            call = calls[0]
            if call["name"] == "defer_to_slow_path":
                return {
                    "can_handle_in_one_call": False,
                    "reason": (call.get("arguments") or {}).get("reason", "Deferred"),
                }
            if call["name"] != fn["name"] or not isinstance(
                call.get("arguments"), dict
            ):
                raise ValueError("Invalid FastPath skill call")
            return {
                "can_handle_in_one_call": True,
                "args": call["arguments"],
                "reason": response.get("content", ""),
            }

        response = await lm(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a strict, text-only fast-path skill parameter extractor and epistemic readiness gate. "
                        "Prefer falling back (`can_handle_in_one_call=false`) whenever any required or UI-affordance value "
                        "must be observed on a downstream page before executing an irreversible action."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            json_schema=J.struct(
                can_handle_in_one_call=J.boolean(),
                is_irreversible_commit=J.boolean(),
                has_unobserved_ui_options=J.boolean(),
                ungrounded_constraints=J.list_of(J.string()),
                reason=J.string(),
                args={"schema": json_schema},
            ),
            key="fast_path_extract",
        )
        return response

    async def try_execute(self, *args, **kwargs):
        self._last_tool_calls = []
        self._last_tool_results = []
        result = await self._try_execute_impl(*args, **kwargs)
        result.tool_calls = self._last_tool_calls
        result.tool_results = self._last_tool_results
        return result

    async def _try_execute_impl(
        self,
        browser: Browser,
        lm: LM,
        task_string: str,
        knowledge_base: KnowledgeBase,
        visible_functions: list[dict[str, Any]],
        retrieval_trace: dict[str, Any] | None,
        store_dir: str,
        allow_recovery: bool = False,
        self_healer: ProductionSelfHealer | None = None,
        disabled_function_names: list[str] | None = None,
        task_id: str = "",
        terminal_url_patterns: list[str] | None = None,
        execution_mode: str = "codegen",
    ) -> FastPathResult:
        t0 = time.perf_counter()
        top_fn, top_prob, reason = self.select_candidate(
            visible_functions, retrieval_trace, knowledge_base, disabled_function_names
        )
        if top_fn is None:
            return FastPathResult(
                attempted=False,
                fallback_to_slow=True,
                fallback_reason=reason,
                rerank_prob=top_prob,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        skill_name = top_fn["name"]
        fn_source = top_fn["source"]
        json_schema = build_skill_json_schema(fn_source)

        # Reject incompatible static capability before spending any LLM tokens.
        if execution_mode == "function_calling":
            static_cap = infer_skill_capability(
                skill_name, source=fn_source, docstring=top_fn.get("docstring", "")
            )
            required_cap = infer_task_required_capability(
                task_string, terminal_url_patterns=terminal_url_patterns
            )
            if not capability_satisfies_task(static_cap, required_cap):
                return FastPathResult(
                    attempted=False,
                    fallback_to_slow=True,
                    skill_name=skill_name,
                    skill_capability=static_cap,
                    rerank_prob=top_prob,
                    fallback_reason=f"CapabilityVeto: {static_cap} cannot complete {required_cap}",
                )

        # 1. 纯文本参数抽取（0 Vision Token）+ 最多 1 次 Pydantic 纠错重试
        validated_res = None
        last_extract: dict[str, Any] = {}
        prev_errors: list[str] | None = None
        for _attempt in range(2):
            try:
                extract = await self.extract_args_text_only(
                    lm,
                    task_string,
                    top_fn,
                    json_schema,
                    previous_errors=prev_errors,
                    **(
                        {"execution_mode": execution_mode}
                        if execution_mode == "function_calling"
                        else {}
                    ),
                )
            except Exception as e:
                return FastPathResult(
                    attempted=True,
                    fallback_to_slow=True,
                    fallback_reason=f"Fast-path parameter extraction failed: {type(e).__name__}: {e}",
                    skill_name=skill_name,
                    rerank_prob=top_prob,
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )

            last_extract = extract if isinstance(extract, dict) else {}
            if not last_extract.get("can_handle_in_one_call", False):
                return FastPathResult(
                    attempted=True,
                    fallback_to_slow=True,
                    fallback_reason=f"Extractor deferred to Slow Path: {last_extract.get('reason', '')}",
                    skill_name=skill_name,
                    rerank_prob=top_prob,
                    epistemic_gate=evaluate_epistemic_commit_gate(
                        skill_name=skill_name,
                        docstring=top_fn.get("docstring", ""),
                        fn_source=fn_source,
                        task_string=task_string,
                        extract=last_extract,
                        validated_args=last_extract.get("args") or {},
                    ).to_dict(),
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )

            raw_args = last_extract.get("args") or {}
            if execution_mode == "function_calling":
                from skillweaver.knowledge_base.generate_schema import (
                    coerce_arguments_to_function_ast,
                )

                fn_node = next(
                    n
                    for n in ast.parse(fn_source).body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                )
                raw_args = coerce_arguments_to_function_ast(fn_node, raw_args)
            validated_res = validate_skill_arguments(fn_source, raw_args)
            if validated_res.valid:
                break
            prev_errors = validated_res.errors

        if validated_res is None or not validated_res.valid:
            return FastPathResult(
                attempted=True,
                fallback_to_slow=True,
                fallback_reason=f"Pydantic schema validation failed: {prev_errors}",
                skill_name=skill_name,
                rerank_prob=top_prob,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # 2. 安全策略门控（高危操作审计 / Dry-Run / HITL 拦截）
        safety = evaluate_safety_policy(
            skill_name=skill_name,
            docstring=top_fn.get("docstring", ""),
            kwargs=validated_res.validated_args,
            policy=self.safety_policy,
        )
        if not safety.allowed:
            return FastPathResult(
                attempted=True,
                succeeded=False,
                blocked_by_safety=True,
                fallback_to_slow=False,
                fallback_reason=f"Blocked by SafetyGate ({safety.action}): {'; '.join(safety.reasons)}",
                skill_name=skill_name,
                rerank_prob=top_prob,
                validated_args=validated_res.validated_args,
                safety_decision=safety.to_dict(),
                final_answer=(
                    f"[SAFETY GATE BLOCKED - {safety.action}] Skill '{skill_name}' with args "
                    f"{json.dumps(validated_res.validated_args, ensure_ascii=False)} requires approval: "
                    f"{'; '.join(safety.reasons)}"
                ),
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # 2.2 确定性能力对齐硬否决（防小模型把只读/检索/预配置技能误判为可一步终结 commit 任务）
        skill_cap = infer_skill_capability(
            skill_name,
            docstring=top_fn.get("docstring", ""),
            source=fn_source,
            kwargs=validated_res.validated_args,
        )
        required_cap = infer_task_required_capability(
            task_string, terminal_url_patterns=terminal_url_patterns
        )
        if not capability_satisfies_task(skill_cap, required_cap):
            return FastPathResult(
                attempted=True,
                succeeded=False,
                fallback_to_slow=True,
                fallback_reason=(
                    f"Blocked by CapabilityVeto: skill '{skill_name}' has static capability "
                    f"'{skill_cap}', which cannot complete a '{required_cap}' task in one FastPath call."
                ),
                skill_name=skill_name,
                skill_capability=skill_cap,
                rerank_prob=top_prob,
                validated_args=validated_res.validated_args,
                safety_decision=safety.to_dict(),
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # 2.5 参数可观测性分级 + 不可逆写操作确定性门控（防首页 0-Vision 盲猜 UI 选项直接锁死下单）
        epistemic = evaluate_epistemic_commit_gate(
            skill_name=skill_name,
            docstring=top_fn.get("docstring", ""),
            fn_source=fn_source,
            task_string=task_string,
            extract=last_extract,
            validated_args=validated_res.validated_args,
        )
        if not epistemic.allowed:
            return FastPathResult(
                attempted=True,
                succeeded=False,
                fallback_to_slow=True,
                fallback_reason=(
                    f"Blocked by EpistemicCommitGate (ungrounded irreversible commit): "
                    f"{'; '.join(epistemic.reasons)}"
                ),
                skill_name=skill_name,
                rerank_prob=top_prob,
                validated_args=validated_res.validated_args,
                safety_decision=safety.to_dict(),
                epistemic_gate=epistemic.to_dict(),
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # 3. 确定性调用 Skill（底层同样挂接 Stagehand 单步自愈 + 0-Token AST 热修）
        kwargs_repr = ", ".join(
            f"{k}={repr(v)}" for k, v in validated_res.validated_args.items()
        )
        call_expr = f"{skill_name}(page, {kwargs_repr})" if kwargs_repr else f"{skill_name}(page)"
        code = (
            "async def act(page):\n"
            f"    receipt = await {call_expr}\n"
            "    print(receipt)\n"
            "    return receipt\n"
        )

        await aprint(f"⚡ [FastPath] Direct execution of Verified skill `{skill_name}` (prob={top_prob})")
        if execution_mode == "function_calling":
            from skillweaver.execution.tool_dispatcher import ToolDispatcher

            dispatcher = ToolDispatcher(
                browser=browser,
                knowledge_base=knowledge_base,
                visible_functions=[top_fn],
                disabled_function_names=(
                    disabled_function_names
                    if disabled_function_names is not None
                    else []
                ),
                store_dir=store_dir,
                lm=lm,
                allow_recovery=allow_recovery,
                safety_policy=self.safety_policy,
            )
            dispatched = await dispatcher.dispatch(self._last_tool_calls[0])
            self._last_tool_results = [dispatched.to_dict()]
            code = dispatched.equivalent_python_code
            exec_result = dispatched.execution_result
        else:
            exec_result = await codegen_do(
                browser=browser,
                knowledge_base=knowledge_base,
                code=code,
                filename=f"{store_dir}/py_fast_0.py",
                disabled_function_names=(
                    disabled_function_names
                    if disabled_function_names is not None
                    else []
                ),
                allow_recovery=allow_recovery,
                recovery_lm=lm,
                as_reference_only=False,
                safety_policy=self.safety_policy,
            )

        hotfix_dicts: list[dict[str, Any]] = []
        recovs = exec_result.get("recovery_results") or []
        if self_healer is not None and recovs:
            hotfix_events = self_healer.apply_recoveries(
                recovs,
                task_id=task_id,
                step=0,
                disabled_function_names=disabled_function_names,
            )
            hotfix_dicts = [h.to_dict() for h in hotfix_events]
            for h in hotfix_events:
                if h.applied:
                    await aprint(
                        f"🩹 [FastPath+SelfHealer] HOTFIXED {h.skill_name} "
                        f"v{h.old_version} -> v{h.new_version}: {h.new_locator}"
                    )

        # 4. 校验执行结果：无异常且回执非空则 1 步直出；否则无损降级到 Slow Path
        if exec_result.get("exception") is not None:
            exc_info = exec_result["exception"]
            return FastPathResult(
                attempted=True,
                succeeded=False,
                fallback_to_slow=True,
                fallback_reason=f"Fast-path execution exception ({exc_info.get('type')}): {(exc_info.get('args') or [''])[0][:180]}",
                skill_name=skill_name,
                rerank_prob=top_prob,
                validated_args=validated_res.validated_args,
                safety_decision=safety.to_dict(),
                epistemic_gate=epistemic.to_dict(),
                python_code=code,
                execution_result=exec_result,
                hotfix_events=hotfix_dicts,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        receipt = exec_result.get("output")
        receipt_outcome, receipt_reason = classify_receipt(receipt)
        if not _is_meaningful_receipt(receipt):
            return FastPathResult(
                attempted=True,
                succeeded=False,
                fallback_to_slow=True,
                fallback_reason=(
                    f"Fast-path skill returned non-success receipt (outcome={receipt_outcome}: "
                    f"{receipt_reason}); continuing via Slow Path."
                ),
                skill_name=skill_name,
                skill_capability=skill_cap,
                receipt_outcome=receipt_outcome,
                rerank_prob=top_prob,
                validated_args=validated_res.validated_args,
                safety_decision=safety.to_dict(),
                epistemic_gate=epistemic.to_dict(),
                python_code=code,
                execution_result=exec_result,
                hotfix_events=hotfix_dicts,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        receipt_text = (
            json.dumps(receipt, ensure_ascii=False)
            if isinstance(receipt, (dict, list))
            else str(receipt)
        )
        return FastPathResult(
            attempted=True,
            succeeded=True,
            fallback_to_slow=False,
            skill_name=skill_name,
            skill_capability=skill_cap,
            receipt_outcome=receipt_outcome,
            rerank_prob=top_prob,
            validated_args=validated_res.validated_args,
            safety_decision=safety.to_dict(),
            epistemic_gate=epistemic.to_dict(),
            python_code=code,
            execution_result=exec_result,
            hotfix_events=hotfix_dicts,
            final_answer=f"Completed via Fast Path (`{skill_name}`). Receipt: {receipt_text}",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
