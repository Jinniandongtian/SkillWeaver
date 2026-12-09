"""Lightweight skill metadata and deterministic, availability-aware alternatives."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Literal
from urllib.parse import urlsplit

from skillweaver.execution.receipt import SkillCapability, infer_skill_capability

SkillLayer = Literal["atomic", "composite"]
PageKind = Literal["home", "search", "detail", "unknown"]


@dataclass(frozen=True)
class SkillProfile:
    name: str
    layer: SkillLayer
    capability: SkillCapability
    dependencies: tuple[str, ...] = ()
    verified: bool = True
    page_patterns: tuple[str, ...] = ()
    allow_void_return: bool = False


@dataclass
class SkillRecommendation:
    skills: list[str] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)


def page_kind(url: str, axtree: str = "", *, needs_followup: bool = False) -> PageKind:
    """Use generic URL/control evidence; never depend on a site's skill names."""
    path = urlsplit(url).path.rstrip("/")
    # Record paths (issues/123, orders/ORD-12, products/B123...) are site independent.
    if len(path.split("/")) >= 3 and re.search(r"\d", path.rsplit("/", 1)[-1]):
        return "detail"
    if re.search(r"(?i)\b(combobox|checkbox|radiogroup|radio|form)\b", axtree):
        return "detail"
    if re.search(r"(?i)(search|results)", path) or re.search(
        r"(?i)\bsearchbox\b", axtree
    ):
        return "search"
    if not path:
        return "home"
    return "detail" if needs_followup else "unknown"


def _matches_pattern(url: str, pattern: str) -> bool:
    path = urlsplit(url).path
    # Metadata accepts route templates /records/<id>, /records/{id}, and globs.
    pieces = re.split(r"(<[^>]+>|\{[^}]+\}|\*)", pattern)
    expression = "".join(
        "[^/?#]+" if p.startswith(("<", "{")) else ".*" if p == "*" else re.escape(p)
        for p in pieces
    )
    return re.fullmatch(expression.rstrip("/") + "/?", path) is not None


class SkillCatalog:
    def __init__(self, profiles: Iterable[SkillProfile] = ()):
        self.profiles = {p.name: p for p in profiles}

    @classmethod
    def from_knowledge_base(cls, kb):
        profiles = []
        metadata = kb.metadata.get("functions", {})
        for fn in kb.get_functions(force_return_all=True):
            entry = metadata.get(fn["name"], {})
            patterns = entry.get("page_patterns") or ()
            if isinstance(patterns, str):
                patterns = (patterns,)
            # An explicit route in a Precondition line is stronger than URL heuristics.
            for line in fn.get("docstring", "").splitlines():
                if re.match(r"(?i)^\s*preconditions?\s*:", line):
                    patterns = (
                        *patterns,
                        *re.findall(r"(?<![\w:/])(/[\w/<>{}.*-]+)", line),
                    )
            capability = infer_skill_capability(
                fn["name"], docstring=fn.get("docstring", ""), source=fn["source"]
            )
            profiles.append(
                SkillProfile(
                    fn["name"],
                    fn["layer"],
                    capability,
                    tuple(fn["dependencies"]),
                    verified=kb.is_tested(fn["name"]),
                    page_patterns=tuple(
                        dict.fromkeys(p.rstrip(".,;") for p in patterns)
                    ),
                    allow_void_return=capability == "read"
                    or entry.get("allow_void_return") is True,
                )
            )
        return cls(profiles)

    def to_dict(self) -> dict:
        return {
            name: {
                "name": p.name,
                "layer": p.layer,
                "capability": p.capability,
                "dependencies": list(p.dependencies),
                "verified": p.verified,
                "page_patterns": list(p.page_patterns),
                "allow_void_return": p.allow_void_return,
            }
            for name, p in self.profiles.items()
        }

    def atomic_dependencies(self, name: str) -> set[str]:
        visited = set()
        pending = list(
            self.profiles.get(
                name, SkillProfile(name, "composite", "read")
            ).dependencies
        )
        leaves = set()
        while pending:
            dependency = pending.pop()
            if dependency in visited:
                continue
            visited.add(dependency)
            profile = self.profiles.get(dependency)
            if profile is None:
                continue
            if profile.layer == "atomic":
                leaves.add(dependency)
            else:
                pending.extend(profile.dependencies)
        return leaves

    def recommend(
        self,
        *,
        failed_skill: str,
        category: str,
        visible: set[str],
        disabled: set[str],
        cooldown: set[str],
        url: str,
        axtree: str = "",
        required_capability: SkillCapability | None = None,
        limit: int = 3,
    ) -> SkillRecommendation:
        source = self.profiles.get(failed_skill)
        dependencies = self.atomic_dependencies(failed_skill)
        followup = category == "needs_followup"
        kind = page_kind(url, axtree, needs_followup=followup)
        result = SkillRecommendation()
        ranked = []
        for name, candidate in self.profiles.items():
            reason = None
            if name == failed_skill:
                reason = "same_failed_skill"
            elif not candidate.verified:
                reason = "not_verified"
            elif name not in visible:
                reason = "not_visible_in_current_task"
            elif name in disabled:
                reason = "disabled"
            elif name in cooldown:
                reason = "on_cooldown"
            elif candidate.page_patterns and not any(
                _matches_pattern(url, p) for p in candidate.page_patterns
            ):
                reason = "page_precondition_mismatch"
            elif candidate.capability == "commit" and required_capability != "commit":
                reason = "task_does_not_require_commit"
            elif (
                candidate.capability in {"stage", "commit"}
                and kind != "detail"
                and not candidate.page_patterns
            ):
                reason = "page_state_not_grounded_for_followup"
            rank = 100
            if reason is None:
                cap = candidate.capability
                atomic = candidate.layer == "atomic"
                if category == "arg_error" and source and source.layer == "composite":
                    reason = "repair_arguments_without_switching_skill"
                elif category == "arg_error":
                    rank = 0 if atomic and cap == "read" else 100
                elif followup:
                    # No search suggestion after a target has already been found.
                    rank = (
                        {"stage": 0, "commit": 1, "read": 3}.get(cap, 100)
                        if atomic
                        else 2 if cap == "commit" else 100
                    )
                elif category == "filter_miss":
                    if atomic and cap in {"search", "read"}:
                        rank = (
                            (0 if name in dependencies else 2)
                            if source and source.layer == "composite"
                            else (0 if source and cap == source.capability else 1)
                        )
                elif source and source.layer == "composite":
                    rank = (
                        0
                        if cap == source.capability
                        else (
                            1
                            if name in dependencies
                            else 2 if atomic and cap == "read" else 100
                        )
                    )
                elif source and source.layer == "atomic":
                    rank = 0 if atomic and cap == "read" else 100
                else:
                    explicit_followup_page = bool(
                        candidate.page_patterns and cap in {"stage", "commit"}
                    )
                    allowed = (
                        {"search", "read"}
                        if kind in {"home", "search", "unknown"}
                        and not explicit_followup_page
                        else {"read", "stage", "commit"}
                    )
                    rank = (
                        {"read": 0, "stage": 1, "commit": 2, "search": 0}[cap]
                        + (0 if atomic else 3)
                        if cap in allowed
                        else 100
                    )
                if rank == 100 and reason is None:
                    reason = "capability_not_suitable_for_failure"
            if reason is not None:
                result.rejected[name] = reason
            else:
                ranked.append((rank, name))
        result.skills = [name for _, name in sorted(ranked)[:limit]]
        for _, name in sorted(ranked)[limit:]:
            result.rejected[name] = "lower_priority_than_selected_candidates"
        return result
