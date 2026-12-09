"""Three-layer deterministic Working Memory for multi-step browser tasks.

Layer 1 — Structured Working Memory Scratchpad:
    Deterministically tracks tried queries, visited/rejected entities (e.g. ASINs,
    item URLs, records), recent exceptions, and per-skill failure streaks across both
    OpenAI Function Calling and CodeGen modes. Rendered ONLY at the tail of the latest
    user observation message so historical Prefix KV-Cache stays byte-for-byte frozen.

Layer 2 — Semantic Failure Escalation & Skill Cooldown:
    Tracks consecutive non-success outcomes per skill (`no_match`, `options_required`,
    `out_of_budget`, `failure`, exceptions). Emits an actionable strategy-switch warning
    at `warn_streak` (default 2) and puts the skill on temporary cooldown for
    `cooldown_steps` (default 2) at `cooldown_streak` (default 3) without mutating the
    frozen OpenAI `tools` schema.

Layer 3 — RL-Ready State Features & Telemetry:
    Exposes a fixed numeric feature dictionary via `to_rl_features()` and compact
    step snapshots for Contextual Bandit / step-level RL routers and offline logging.
"""

from __future__ import annotations

import ast
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote_plus, urlsplit

from skillweaver.execution.receipt import classify_receipt, infer_skill_capability
from skillweaver.execution.failure_attribution import FailureCategory, classify_failure
from skillweaver.execution.skill_catalog import SkillCatalog, SkillProfile, page_kind
from skillweaver.exploration.loop_guard import compute_state_signature

_PRICE_NUM_RE = re.compile(r"\$?\s*([0-9]+(?:\.[0-9]+)?)")
_META_TOOL_NAMES = frozenset(
    {
        "execute_playwright_code",
        "terminate_task",
        "run_skill_sequence",
        "defer_to_slow_path",
    }
)
# Missing/invalid receipts alone do not prove failure: DOM actions often return None.
# LoopGuard independently detects actions that leave both URL and page unchanged.
_REJECTED_STATUSES = frozenset(
    {
        "no_match",
        "not_found",
        "out_of_budget",
        "keyword_mismatch",
        "not_offered",
        "failure",
        "failed",
        "error",
        "rejected",
    }
)


@dataclass
class QueryAttempt:
    step: int
    skill_name: str
    query: str
    status: str
    receipt_class: str
    url: str = ""


@dataclass
class EntityNote:
    entity_id: str
    status: str
    step: int
    title: str = ""
    price: str = ""
    reason: str = ""
    url: str = ""


@dataclass
class MemoryStepUpdate:
    step: int
    primary_skill: str
    receipt_class: str
    status_label: str
    is_semantic_failure: bool
    semantic_failure_signature: str | None = None
    escalation_warning: str | None = None
    newly_cooled_down: list[str] = field(default_factory=list)
    active_cooldowns: dict[str, int] = field(default_factory=dict)
    failure_category: FailureCategory | None = None
    recommended_skills: list[str] = field(default_factory=list)
    recommendation_rejections: dict[str, str] = field(default_factory=dict)
    page_changed: bool | None = None
    void_return_allowed: bool = False


def _extract_query_from_url(url: str) -> str:
    if not url:
        return ""
    try:
        qs = parse_qs(urlsplit(url).query)
        for key in ("q", "query", "search", "keyword"):
            vals = qs.get(key)
            if vals and vals[0].strip():
                return unquote_plus(vals[0]).strip()
    except Exception:
        pass
    return ""


def _extract_entity_id_from_url(url: str) -> str:
    if not url:
        return ""
    parts = [part for part in urlsplit(url).path.split("/") if part]
    if len(parts) >= 2 and re.search(r"\d", parts[-1]):
        return parts[-1]
    return ""


def _extract_price_str(output: Any) -> str:
    if not isinstance(output, dict):
        return ""
    for key in ("price_value", "price", "displayed_price", "current_price"):
        val = output.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return f"${val:.2f}"
        if isinstance(val, str) and val.strip():
            m = _PRICE_NUM_RE.search(val)
            if m:
                return f"${m.group(1)}"
            return val.strip()[:24]
    info = output.get("info")
    if isinstance(info, dict):
        return _extract_price_str(info)
    return ""


def _extract_status_label(
    output: Any, receipt_class: str, exception: Any, validation_error: str
) -> str:
    if validation_error:
        return "validation_error"
    if exception:
        if isinstance(exception, dict):
            return str(exception.get("type") or "exception")
        return type(exception).__name__
    if isinstance(output, dict):
        for key in ("status", "outcome"):
            v = output.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip().lower()
    return receipt_class


def _extract_calls_from_python_code(
    code: str, known_skill_names: set[str]
) -> list[tuple[str, dict[str, Any]]]:
    """Extract (skill_name, literal_kwargs) calls from generated Python code via AST."""
    if not code or not code.strip():
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    found: list[tuple[str, dict[str, Any]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        fn_name = node.func.id
        if known_skill_names:
            if fn_name not in known_skill_names:
                continue
        elif fn_name in {
            "print",
            "len",
            "str",
            "int",
            "float",
            "list",
            "dict",
            "set",
            "range",
            "min",
            "max",
            "sum",
            "any",
            "all",
            "act",
        }:
            continue

        kwargs: dict[str, Any] = {}
        for kw in node.keywords:
            if kw.arg:
                try:
                    kwargs[kw.arg] = ast.literal_eval(kw.value)
                except Exception:
                    pass
        # Also inspect first non-`page` positional string literal as potential query
        if "query" not in kwargs and len(node.args) >= 2:
            try:
                first_arg = ast.literal_eval(node.args[1])
                if isinstance(first_arg, str) and first_arg.strip():
                    kwargs["_pos1"] = first_arg.strip()
            except Exception:
                pass
        found.append((fn_name, kwargs))
    return found


def _compact_error_hint(exception: Any, validation_error: str) -> str:
    if validation_error:
        low = validation_error.lower()
        if "cooldown" in low:
            return ""
        return f"ValidationError: {validation_error[:110]}"
    if isinstance(exception, dict):
        etype = str(exception.get("type") or "Error")
        args = exception.get("args") or []
        msg = str(args[0]) if args else ""
        msg_first = msg.splitlines()[0][:110] if msg else ""
        if "strict mode violation" in msg.lower():
            return "Ambiguous locator (strict mode violation): use an exact accessible name or scope to the observed container."
        if msg_first:
            return f"{etype}: {msg_first}"
        return etype
    return ""


class TaskWorkingMemory:
    """Per-task deterministic working memory, skill cooldown controller, and RL feature tracker."""

    def __init__(
        self,
        *,
        known_skill_names: Iterable[str] = (),
        skill_catalog: SkillCatalog | None = None,
        visible_skill_names: Iterable[str] | None = None,
        disabled_skill_names: Iterable[str] = (),
        required_capability: str | None = None,
        fallback_tool: str | None = None,
        warn_streak: int = 2,
        cooldown_streak: int = 3,
        cooldown_steps: int = 2,
        max_queries_history: int = 12,
        max_entities_history: int = 16,
    ):
        if warn_streak < 1 or cooldown_streak < warn_streak:
            raise ValueError("Require 1 <= warn_streak <= cooldown_streak")
        if cooldown_steps < 1:
            raise ValueError("Require cooldown_steps >= 1")

        self.catalog = (
            skill_catalog
            if skill_catalog is not None
            else SkillCatalog(
                SkillProfile(
                    str(name),
                    "atomic" if str(name).startswith("prim_") else "composite",
                    infer_skill_capability(str(name)),
                    verified=False,
                )
                for name in known_skill_names
            )
        )
        self.known_skill_names = set(self.catalog.profiles) | set(known_skill_names)
        self.visible_skill_names = set(
            self.catalog.profiles
            if visible_skill_names is None
            else visible_skill_names
        )
        self.disabled_skill_names = set(disabled_skill_names)
        self.required_capability = required_capability
        self.fallback_tool = fallback_tool
        self.last_failure_category: FailureCategory | None = None
        self.last_recommended_skills: list[str] = []
        self.last_recommendation_rejections: dict[str, str] = {}
        self.last_strategy_hint = ""
        self.last_page_changed: bool | None = None
        self._last_url: str | None = None
        self._last_axtree: str | None = None
        self._void_no_progress_streak = 0
        self.skill_failure_categories: dict[str, FailureCategory] = {}
        self.warn_streak = warn_streak
        self.cooldown_streak = cooldown_streak
        self.cooldown_steps = cooldown_steps
        self.max_queries_history = max_queries_history
        self.max_entities_history = max_entities_history

        self.tried_queries: list[QueryAttempt] = []
        self._seen_queries: set[str] = set()
        self.visited_entities: dict[str, EntityNote] = {}
        self.skill_fail_streaks: dict[str, int] = {}
        self.skill_total_calls: dict[str, int] = {}
        self.skill_total_failures: dict[str, int] = {}
        self.cooldown_remaining: dict[str, int] = {}
        self.cooldown_reasons: dict[str, str] = {}
        self.error_notes: list[str] = []
        self.events: list[dict[str, Any]] = []

        self.consecutive_semantic_failures: int = 0
        self.last_semantic_failure_sig: str | None = None
        self.last_step_failed: bool = False
        self.last_primary_skill: str = ""
        self.last_receipt_class: str = ""

    def set_initial_state(self, relative_url: str, axtree_string: str) -> None:
        self._last_url, self._last_axtree = relative_url, axtree_string

    def _recommendation_category(
        self, name: str, category: FailureCategory
    ) -> FailureCategory:
        if name in self.active_cooldown_skills():
            return self.skill_failure_categories.get(name, "locator_or_env")
        profile = self.catalog.profiles.get(name)
        if profile and (
            not profile.verified
            or name not in self.visible_skill_names
            or name in self.disabled_skill_names
        ):
            return "locator_or_env"
        return category

    def set_available_skills(
        self, visible: Iterable[str], disabled: Iterable[str] = ()
    ) -> None:
        self.visible_skill_names, self.disabled_skill_names = set(visible), set(
            disabled
        )
        if self.last_failure_category:
            selection = self.catalog.recommend(
                failed_skill=self.last_primary_skill,
                category=self._recommendation_category(
                    self.last_primary_skill, self.last_failure_category
                ),
                visible=self.visible_skill_names,
                disabled=self.disabled_skill_names,
                cooldown=set(self.active_cooldown_skills()),
                url=self._last_url or "",
                axtree=self._last_axtree or "",
                required_capability=self.required_capability,
            )
            self.last_recommended_skills = selection.skills
            self.last_recommendation_rejections = selection.rejected
            self.last_strategy_hint = self._strategy_hint(
                self.last_primary_skill, self.last_failure_category, selection.skills
            )

    def active_cooldown_skills(self) -> dict[str, str]:
        """Return `{skill_name: reason}` for skills currently on cooldown."""
        return {
            name: self.cooldown_reasons.get(
                name,
                f"Skill {name!r} is on cooldown ({rem} step(s) left); switch to atomic primitives or direct page actions.",
            )
            for name, rem in self.cooldown_remaining.items()
            if rem > 0
        }

    def _tick_cooldowns(
        self, executed_skills: set[str], blocked_by_cooldown: set[str]
    ) -> None:
        """Decrement cooldown counters when the agent actually tried a non-blocked action."""
        if blocked_by_cooldown and not (executed_skills - blocked_by_cooldown):
            # Agent tried to spam a cooled-down skill; do not burn cooldown turns.
            return
        expired: list[str] = []
        for skill_name in list(self.cooldown_remaining.keys()):
            if skill_name in blocked_by_cooldown:
                continue
            self.cooldown_remaining[skill_name] -= 1
            if self.cooldown_remaining[skill_name] <= 0:
                expired.append(skill_name)
        for skill_name in expired:
            self.cooldown_remaining.pop(skill_name, None)
            self.cooldown_reasons.pop(skill_name, None)
            # Give the skill a clean slate once cooldown expires.
            self.skill_fail_streaks[skill_name] = 0

    def _record_query(
        self,
        step: int,
        skill_name: str,
        query: str,
        status: str,
        receipt_class: str,
        url: str,
    ) -> None:
        q_clean = " ".join((query or "").split()).strip()
        if not q_clean:
            return
        self._seen_queries.add(q_clean.lower())
        self.tried_queries.append(
            QueryAttempt(
                step=step,
                skill_name=skill_name,
                query=q_clean[:80],
                status=status,
                receipt_class=receipt_class,
                url=url,
            )
        )
        if len(self.tried_queries) > self.max_queries_history:
            self.tried_queries = self.tried_queries[-self.max_queries_history :]

    def _record_entity(
        self,
        step: int,
        output: Any,
        url: str,
        status: str,
    ) -> None:
        entity_id = ""
        title = ""
        reason = ""
        price = _extract_price_str(output)
        eff_url = url

        if isinstance(output, dict):
            info = output.get("info") if isinstance(output.get("info"), dict) else {}
            entity_id = str(
                output.get("asin")
                or output.get("selected_asin")
                or info.get("asin")
                or output.get("id")
                or ""
            ).strip()
            title = str(output.get("title") or info.get("title") or "").strip()
            reason = str(output.get("reason") or output.get("message") or "").strip()
            eff_url = str(output.get("url") or info.get("url") or url or "")

        if not entity_id:
            entity_id = _extract_entity_id_from_url(eff_url)
        if not entity_id:
            return

        # Keep insertion order bounded by most-recently updated entity.
        if entity_id in self.visited_entities:
            del self.visited_entities[entity_id]
        self.visited_entities[entity_id] = EntityNote(
            entity_id=entity_id,
            status=status,
            step=step,
            title=title[:64],
            price=price,
            reason=reason[:72],
            url=eff_url,
        )
        while len(self.visited_entities) > self.max_entities_history:
            oldest = next(iter(self.visited_entities))
            del self.visited_entities[oldest]

    def _record_error_note(self, note: str) -> None:
        clean = note.strip()
        if not clean:
            return
        if clean in self.error_notes:
            self.error_notes.remove(clean)
        self.error_notes.append(clean)
        if len(self.error_notes) > 4:
            self.error_notes = self.error_notes[-4:]

    def _extract_step_invocations(self, action: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize an action (FC single call, FC sequence, FastPath, or CodeGen) into uniform records."""
        records: list[dict[str, Any]] = []
        tool_calls = action.get("tool_calls") or []
        tool_results = action.get("tool_results") or []

        if tool_calls:
            for idx, call in enumerate(tool_calls):
                name = str(call.get("name") or "")
                args = (
                    call.get("arguments")
                    if isinstance(call.get("arguments"), dict)
                    else {}
                )
                res_obj = tool_results[idx] if idx < len(tool_results) else {}
                exec_res = res_obj.get("execution_result") or action.get("result") or {}
                val_err = str(res_obj.get("validation_error") or "")

                if name == "run_skill_sequence":
                    out_dict = exec_res.get("output")
                    seq_steps = (
                        out_dict.get("steps") if isinstance(out_dict, dict) else None
                    )
                    arg_steps = (
                        args.get("steps") if isinstance(args.get("steps"), list) else []
                    )
                    if isinstance(seq_steps, list) and seq_steps:
                        for sub in seq_steps:
                            sub_idx = sub.get("index", 0)
                            sub_args = (
                                arg_steps[sub_idx].get("arguments", {})
                                if isinstance(sub_idx, int)
                                and 0 <= sub_idx < len(arg_steps)
                                and isinstance(arg_steps[sub_idx], dict)
                                else {}
                            )
                            sub_res = sub.get("result") or {}
                            records.append(
                                {
                                    "skill_name": str(sub.get("skill_name") or ""),
                                    "args": (
                                        sub_args if isinstance(sub_args, dict) else {}
                                    ),
                                    "execution_result": sub_res,
                                    "receipt_class": str(
                                        sub.get("receipt_class")
                                        or classify_receipt(sub_res.get("output"))[0]
                                    ),
                                    "validation_error": "",
                                }
                            )
                    else:
                        records.append(
                            {
                                "skill_name": name,
                                "args": args,
                                "execution_result": exec_res,
                                "receipt_class": str(
                                    res_obj.get("receipt_class") or "failure"
                                ),
                                "validation_error": val_err,
                            }
                        )
                    if isinstance(seq_steps, list) and seq_steps and val_err:
                        records.append(
                            {
                                "skill_name": name,
                                "args": args,
                                "execution_result": exec_res,
                                "receipt_class": "invalid",
                                "validation_error": val_err,
                            }
                        )
                elif name == "execute_playwright_code":
                    equiv_code = str(
                        res_obj.get("equivalent_python_code")
                        or action.get("python_code")
                        or args.get("python_code")
                        or ""
                    )
                    ast_calls = _extract_calls_from_python_code(
                        equiv_code, self.known_skill_names
                    )
                    primary = (
                        ast_calls[-1][0] if ast_calls else "execute_playwright_code"
                    )
                    inferred_args = ast_calls[-1][1] if ast_calls else {}
                    records.append(
                        {
                            "skill_name": primary,
                            "args": inferred_args,
                            "execution_result": exec_res,
                            "receipt_class": str(
                                res_obj.get("receipt_class")
                                or (
                                    "failure"
                                    if exec_res.get("exception")
                                    else classify_receipt(exec_res.get("output"))[0]
                                )
                            ),
                            "validation_error": val_err,
                        }
                    )
                else:
                    records.append(
                        {
                            "skill_name": name,
                            "args": args,
                            "execution_result": exec_res,
                            "receipt_class": str(
                                res_obj.get("receipt_class")
                                or (
                                    "failure"
                                    if exec_res.get("exception")
                                    else classify_receipt(exec_res.get("output"))[0]
                                )
                            ),
                            "validation_error": val_err,
                        }
                    )
            return records

        # CodeGen / FastPath fallback without tool_calls
        exec_res = action.get("result") or {}
        code = str(action.get("python_code") or "")
        ast_calls = _extract_calls_from_python_code(code, self.known_skill_names)
        if ast_calls:
            # Prefer a non-primitive composite skill if present in the step, else last skill called.
            non_prim = [
                c
                for c in ast_calls
                if self.catalog.profiles.get(c[0])
                and self.catalog.profiles[c[0]].layer == "composite"
            ]
            chosen_name, chosen_args = non_prim[-1] if non_prim else ast_calls[-1]
        elif action.get("terminate_with_result"):
            chosen_name, chosen_args = "terminate_task", {}
        else:
            chosen_name, chosen_args = "raw_playwright", {}

        r_class = (
            "failure"
            if exec_res.get("exception")
            else classify_receipt(exec_res.get("output"))[0]
        )
        records.append(
            {
                "skill_name": chosen_name,
                "args": chosen_args,
                "execution_result": exec_res,
                "receipt_class": r_class,
                "validation_error": "",
            }
        )
        return records

    def observe_action(
        self,
        *,
        step: int,
        action: dict[str, Any],
        relative_url: str,
        axtree_string: str | None = None,
        previous_relative_url: str | None = None,
        previous_axtree_string: str | None = None,
    ) -> MemoryStepUpdate:
        """Attribute failures using receipts AND before/after page observations."""
        before_url = (
            self._last_url if previous_relative_url is None else previous_relative_url
        )
        before_ax = (
            self._last_axtree
            if previous_axtree_string is None
            else previous_axtree_string
        )
        page_changed = None
        if (
            before_url is not None
            and before_ax is not None
            and axtree_string is not None
        ):
            page_changed = compute_state_signature(
                before_url, before_ax
            ) != compute_state_signature(relative_url, axtree_string)
        self._last_url, self._last_axtree = relative_url, axtree_string
        self.last_page_changed = page_changed
        invocations = self._extract_step_invocations(action)
        void_return_allowed = bool(invocations) and all(
            inv["execution_result"].get("output") is None
            and inv["execution_result"].get("exception") is None
            and not inv["validation_error"]
            and self.catalog.profiles.get(inv["skill_name"]) is not None
            and (
                self.catalog.profiles[inv["skill_name"]].capability == "read"
                or self.catalog.profiles[inv["skill_name"]].allow_void_return
            )
            for inv in invocations
        )
        executed_skills: set[str] = set()
        blocked_by_cooldown: set[str] = set()
        newly_cooled_down: list[str] = []
        primary_skill, final_receipt_class, final_status_label = (
            "",
            "legacy_unknown",
            "unknown",
        )
        failure = None
        void_observed = False
        warning_due = False
        for inv in invocations:
            skill_name, args, exec_res = (
                inv["skill_name"],
                inv["args"],
                inv["execution_result"],
            )
            val_err = inv["validation_error"]
            exc, output = exec_res.get("exception"), exec_res.get("output")
            r_class = inv["receipt_class"]
            status_label = _extract_status_label(output, r_class, exc, val_err)
            profile = self.catalog.profiles.get(skill_name)
            allow_void = bool(
                profile and (profile.allow_void_return or profile.capability == "read")
            )
            eligible_void = (
                output is None
                and page_changed is False
                and not allow_void
                and not exc
                and not val_err
                and skill_name != "terminate_task"
            )
            void_observed |= eligible_void
            category = classify_failure(
                status_label=status_label,
                receipt_class=r_class,
                output=output,
                exception=exc,
                validation_error=val_err,
                page_unchanged=page_changed is False,
                void_streak=self._void_no_progress_streak + 1 if eligible_void else 0,
                allow_void_return=allow_void,
            )
            if skill_name == "terminate_task" and not exc and not val_err:
                category = None
            # A later successful substep must not hide an earlier sequence failure.
            if category is not None:
                failure = (skill_name, r_class, status_label, category)
            elif failure is None:
                primary_skill, final_receipt_class, final_status_label = (
                    skill_name,
                    r_class,
                    status_label,
                )

            if val_err and "cooldown" in val_err.lower():
                blocked_by_cooldown.add(skill_name)
                continue
            executed_skills.add(skill_name)
            real_skill = bool(profile and skill_name not in _META_TOOL_NAMES)
            if real_skill:
                self.skill_total_calls[skill_name] = (
                    self.skill_total_calls.get(skill_name, 0) + 1
                )
            query = ""
            if isinstance(args, dict):
                query = (
                    args.get("query")
                    or args.get("search_query")
                    or args.get("_pos1")
                    or ""
                )
            if not query and isinstance(output, dict):
                query = output.get("query") or ""
            if not isinstance(query, str):
                query = ""
            query = query or _extract_query_from_url(relative_url)
            if query and skill_name != "terminate_task":
                self._record_query(
                    step=step,
                    skill_name=skill_name or "unknown",
                    query=query,
                    status=status_label,
                    receipt_class=r_class,
                    url=relative_url,
                )
            self._record_entity(
                step=step, output=output, url=relative_url, status=status_label
            )
            hint = _compact_error_hint(exc, val_err)
            if hint:
                self._record_error_note(hint)
            if not real_skill:
                continue
            if category is not None:
                self.skill_total_failures[skill_name] = (
                    self.skill_total_failures.get(skill_name, 0) + 1
                )
            # Parameter repair never disables a capability; atomic filter misses never
            # disable the execution substrate. Only repeated locator failures cool an atomic.
            cooldown_eligible = (
                category is not None
                and category != "arg_error"
                and (profile.layer == "composite" or category == "locator_or_env")
            )
            if cooldown_eligible:
                previous_category = self.skill_failure_categories.get(skill_name)
                streak = self.skill_fail_streaks.get(skill_name, 0) + 1
                if profile.layer == "atomic" and previous_category != category:
                    streak = 1
                self.skill_fail_streaks[skill_name] = streak
                self.skill_failure_categories[skill_name] = category
                warning_due |= streak >= self.warn_streak
                if streak >= self.cooldown_streak:
                    duration = 1 if profile.layer == "atomic" else self.cooldown_steps
                    self.cooldown_remaining[skill_name] = duration
                    self.cooldown_reasons[skill_name] = (
                        f"Skill `{skill_name}` is on cooldown for {duration} step(s) after {streak} failures "
                        f"(category: {category}); use the current working-memory alternatives."
                    )
                    newly_cooled_down.append(skill_name)
                    self.events.append(
                        {
                            "step": step,
                            "event": "skill_cooldown",
                            "skill": skill_name,
                            "streak": streak,
                            "status": status_label,
                            "failure_category": category,
                            "cooldown_steps": duration,
                        }
                    )
            else:
                self.skill_fail_streaks[skill_name] = 0
                self.skill_failure_categories.pop(skill_name, None)
        self._void_no_progress_streak = (
            self._void_no_progress_streak + 1 if void_observed else 0
        )
        if self.cooldown_remaining:
            preserved = {
                name: self.cooldown_remaining[name] for name in newly_cooled_down
            }
            self._tick_cooldowns(executed_skills, blocked_by_cooldown)
            self.cooldown_remaining.update(preserved)

        category = None
        recommendations, rejected = [], {}
        strategy = ""
        if failure is not None:
            primary_skill, final_receipt_class, final_status_label, category = failure
            selection = self.catalog.recommend(
                failed_skill=primary_skill,
                category=self._recommendation_category(primary_skill, category),
                visible=self.visible_skill_names,
                disabled=self.disabled_skill_names,
                cooldown=set(self.active_cooldown_skills()),
                url=relative_url,
                axtree=axtree_string or "",
                required_capability=self.required_capability,
            )
            recommendations, rejected = selection.skills, selection.rejected
            strategy = self._strategy_hint(primary_skill, category, recommendations)
            self.consecutive_semantic_failures += 1
            self.last_semantic_failure_sig = f"{primary_skill or 'action'}:{category}"
            self.last_step_failed = True
            self.events.append(
                {
                    "step": step,
                    "event": "failure_attribution",
                    "skill": primary_skill,
                    "failure_category": category,
                    "status": final_status_label,
                    "recommended_skills": recommendations,
                    "recommendation_rejections": rejected,
                    "page_changed": page_changed,
                }
            )
        else:
            self.consecutive_semantic_failures = 0
            self.last_semantic_failure_sig = None
            self.last_step_failed = False
        self.last_primary_skill, self.last_receipt_class = (
            primary_skill,
            final_receipt_class,
        )
        self.last_failure_category = category
        self.last_recommended_skills, self.last_recommendation_rejections = (
            recommendations,
            rejected,
        )
        self.last_strategy_hint = strategy
        warning = None
        if category is not None:
            prefix = (
                "WorkingMemory Cooldown"
                if newly_cooled_down
                else (
                    "WorkingMemory Strategy Warning"
                    if warning_due
                    else "WorkingMemory Guidance"
                )
            )
            warning = f"[{prefix}] {strategy}"
        return MemoryStepUpdate(
            step=step,
            primary_skill=primary_skill,
            receipt_class=final_receipt_class,
            status_label=final_status_label,
            is_semantic_failure=category is not None,
            semantic_failure_signature=self.last_semantic_failure_sig,
            escalation_warning=warning,
            newly_cooled_down=newly_cooled_down,
            active_cooldowns=dict(self.cooldown_remaining),
            failure_category=category,
            recommended_skills=recommendations,
            recommendation_rejections=rejected,
            page_changed=page_changed,
            void_return_allowed=void_return_allowed and category is None,
        )

    def _strategy_hint(
        self, skill_name: str, category: FailureCategory, candidates: list[str]
    ) -> str:
        profile = self.catalog.profiles.get(skill_name)
        atomic = bool(profile and profile.layer == "atomic")
        on_cooldown = skill_name in self.active_cooldown_skills()
        if on_cooldown and category == "arg_error":
            category = self.skill_failure_categories.get(skill_name, "locator_or_env")
        if profile and (
            not profile.verified
            or skill_name not in self.visible_skill_names
            or skill_name in self.disabled_skill_names
        ):
            text = f"`{skill_name}` is not currently callable (hidden, disabled or unverified). Use an available verified alternative."
        elif category == "arg_error":
            text = f"`{skill_name}`: repair parameter types/required fields against its schema and observed A11y control labels; do not retry unchanged arguments."
        elif category == "needs_followup":
            text = "A target was found but needs follow-up. Do not restart search; inspect current controls, stage the required selections, then verify any requested commit."
        elif category == "filter_miss":
            text = (
                "Relax filters/query terms or check pagination without repeating tried queries."
                if atomic
                else f"Decompose `{skill_name}` into available search/read dependencies and inspect results rather than repeating the same workflow."
            )
        elif category == "locator_or_env":
            text = "Inspect the current A11y state and locator preconditions; use an exact/scoped selector or a matching verified alternative."
        else:
            text = "Repeated void results with unchanged URL and A11y show no progress; inspect the page and change strategy."
        if candidates:
            text += (
                " Available alternatives: "
                + ", ".join(f"`{name}`" for name in candidates)
                + "."
            )
        elif category != "arg_error":
            text += " No verified alternative currently satisfies visibility, availability and page/task constraints."
        if self.fallback_tool and category in {"locator_or_env", "no_progress_void"}:
            text += f" If verified skills do not fit, use `{self.fallback_tool}` against the current A11y observation."
        if on_cooldown:
            text = (
                f"`{skill_name}` is on cooldown. Stop retrying it until cooldown expires. "
                + text
            )
        return text

    def format_prompt_block(
        self,
        *,
        max_queries: int = 6,
        max_entities: int = 8,
    ) -> str:
        """Render a compact, high-signal working memory block for the latest user observation."""
        lines: list[str] = []

        if self.tried_queries:
            recent_q = self.tried_queries[-max_queries:]
            q_bits = [f'"{q.query}" ({q.status})' for q in recent_q]
            lines.append(
                f"- Tried queries ({len(self.tried_queries)}): " + "; ".join(q_bits)
            )

        if self.visited_entities:
            recent_e = list(self.visited_entities.values())[-max_entities:]
            e_bits: list[str] = []
            for ent in recent_e:
                detail_parts = [ent.status]
                if ent.price:
                    detail_parts.append(ent.price)
                e_bits.append(f"{ent.entity_id} ({', '.join(detail_parts)})")
            lines.append(
                f"- Visited items ({len(self.visited_entities)}): " + "; ".join(e_bits)
            )

        active_cd = self.active_cooldown_skills()
        if active_cd:
            cd_bits = [
                f"{name} ({self.cooldown_remaining.get(name, 0)} step(s) left)"
                for name in active_cd
            ]
            lines.append(
                "- Skills ON COOLDOWN (blocked—do NOT call): "
                + ", ".join(cd_bits)
                + ". Switch to atomic primitives or inspect the current page directly."
            )

        warn_skills = [
            f"{name} failed {cnt}x in a row"
            for name, cnt in self.skill_fail_streaks.items()
            if cnt >= self.warn_streak and name not in active_cd
        ]
        if warn_skills:
            lines.append(
                "- Repeated failure alert: "
                + "; ".join(warn_skills)
                + " — do NOT keep tweaking the same call; change strategy!"
            )

        if self.error_notes:
            lines.append(
                "- Recent pitfalls to avoid: " + " | ".join(self.error_notes[-2:])
            )

        if self.last_strategy_hint:
            lines.append(
                f"- Failure category: {self.last_failure_category}. {self.last_strategy_hint}"
            )

        if not lines:
            return ""
        return (
            "=== WORKING MEMORY (Auto-Tracked; Do NOT Repeat Failed Paths) ===\n"
            + "\n".join(lines)
        )

    def to_rl_features(self, *, step: int, current_url: str = "") -> dict[str, float]:
        """Export fixed-schema numeric state features for Contextual Bandit / step-level RL."""
        rejected_count = sum(
            1
            for ent in self.visited_entities.values()
            if ent.status in _REJECTED_STATUSES
        )
        max_streak = max(self.skill_fail_streaks.values(), default=0)
        kind = page_kind(current_url, self._last_axtree or "")
        return {
            "step_idx": float(step),
            "tried_queries_count": float(len(self.tried_queries)),
            "unique_queries_count": float(len(self._seen_queries)),
            "visited_entities_count": float(len(self.visited_entities)),
            "rejected_entities_count": float(rejected_count),
            "max_skill_fail_streak": float(max_streak),
            "total_skill_calls": float(sum(self.skill_total_calls.values())),
            "total_skill_failures": float(sum(self.skill_total_failures.values())),
            "active_cooldown_count": float(len(self.active_cooldown_skills())),
            "consecutive_semantic_failures": float(self.consecutive_semantic_failures),
            "last_step_failed": 1.0 if self.last_step_failed else 0.0,
            "on_item_page": 1.0 if kind == "detail" else 0.0,
            "on_search_page": 1.0 if kind == "search" else 0.0,
            "last_skill_is_composite": float(
                bool(
                    self.catalog.profiles.get(self.last_primary_skill)
                    and self.catalog.profiles[self.last_primary_skill].layer
                    == "composite"
                )
            ),
            "last_failure_is_filter_miss": float(
                self.last_failure_category == "filter_miss"
            ),
            "last_failure_is_needs_followup": float(
                self.last_failure_category == "needs_followup"
            ),
            "last_failure_is_arg_error": float(
                self.last_failure_category == "arg_error"
            ),
            "last_failure_is_locator_error": float(
                self.last_failure_category == "locator_or_env"
            ),
            "last_failure_is_no_progress_void": float(
                self.last_failure_category == "no_progress_void"
            ),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_catalog": self.catalog.to_dict(),
            "visible_skill_names": sorted(self.visible_skill_names),
            "disabled_skill_names": sorted(self.disabled_skill_names),
            "tried_queries": [asdict(q) for q in self.tried_queries],
            "visited_entities": {
                k: asdict(v) for k, v in self.visited_entities.items()
            },
            "skill_fail_streaks": dict(self.skill_fail_streaks),
            "skill_total_calls": dict(self.skill_total_calls),
            "skill_total_failures": dict(self.skill_total_failures),
            "cooldown_remaining": dict(self.cooldown_remaining),
            "error_notes": list(self.error_notes),
            "events": list(self.events),
            "consecutive_semantic_failures": self.consecutive_semantic_failures,
            "last_semantic_failure_sig": self.last_semantic_failure_sig,
            "last_failure_category": self.last_failure_category,
            "last_recommended_skills": list(self.last_recommended_skills),
            "last_recommendation_rejections": dict(self.last_recommendation_rejections),
            "skill_failure_categories": dict(self.skill_failure_categories),
        }
