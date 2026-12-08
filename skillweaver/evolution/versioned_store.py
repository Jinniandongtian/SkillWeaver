"""OpenViking 风格三态版本化技能库（Draft / Verified / Deprecated + 版本快照 + 一键回滚）。

目录落盘结构（人类可读、可审计）：
  skill_store/
  ├── registry.json             # 完整元数据、版本状态、Replay Gate 报告与审计历史
  ├── draft/<name>_v<k>.py      # 待验证草稿（绝不直接暴露给生产路由）
  ├── verified/<name>_v<k>.py   # 通过静态安检 + 回放门控的正式版本
  └── deprecated/<name>_v<k>.py # 被替代/被拒/被回滚的历史快照（支持随时回滚）
"""

from __future__ import annotations

import ast
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from skillweaver.knowledge_base.skill_card import (
    SkillLayer,
    build_skill_views,
    extract_skill_dependencies,
    infer_skill_layer,
    topological_sort_skills,
)

from skillweaver.knowledge_base.storage_format import SKILL_SCHEMA_VERSION, validate_library_metadata

SkillState = Literal["draft", "verified", "deprecated"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class SkillVersion:
    name: str
    version: int
    state: SkillState
    source: str
    reference: str
    created_at: str = field(default_factory=_utc_now)
    gate_passed: bool = False
    gate_report: dict[str, Any] | None = None
    note: str = ""
    caller_card: str = ""
    maintainer_notes: str = ""
    layer: SkillLayer = "atomic"
    dependencies: list[str] = field(default_factory=list)

    def __post_init__(self):
        card, notes = build_skill_views(self.source)
        self.caller_card = card
        if not self.maintainer_notes:
            self.maintainer_notes = notes


@dataclass
class SkillLifecycleEvent:
    event: str  # "draft_created" | "promoted" | "rejected" | "deprecated" | "rollback"
    version: int
    reference: str
    reason: str = ""
    timestamp: str = field(default_factory=_utc_now)


@dataclass
class SkillRecord:
    name: str
    active_version: int | None = None  # 当前生效的 Verified 版本号；None 表示尚无已验证版本
    versions: list[SkillVersion] = field(default_factory=list)
    history: list[SkillLifecycleEvent] = field(default_factory=list)
    regression_cases: list[dict[str, Any]] = field(default_factory=list)
    regression_setups: dict[str, str] = field(default_factory=dict)


class VersionedSkillStore:
    """三态版本化技能注册表：隔离 Draft 与 Verified，杜绝直接覆盖导致的进化退化。"""

    def __init__(self, records: dict[str, SkillRecord] | None = None) -> None:
        self.records: dict[str, SkillRecord] = dict(records or {})

    def _get_or_create_record(self, name: str) -> SkillRecord:
        if name not in self.records:
            self.records[name] = SkillRecord(name=name)
        return self.records[name]

    def get_version(self, name: str, version: int) -> SkillVersion | None:
        rec = self.records.get(name)
        if not rec:
            return None
        return next((v for v in rec.versions if v.version == version), None)

    def get_active_verified(self, name: str) -> SkillVersion | None:
        rec = self.records.get(name)
        if not rec or rec.active_version is None:
            return None
        v = self.get_version(name, rec.active_version)
        return v if (v is not None and v.state == "verified") else None

    def get_latest_version(self, name: str) -> SkillVersion | None:
        rec = self.records.get(name)
        if not rec or not rec.versions:
            return None
        return rec.versions[-1]

    def submit_draft(
        self,
        name: str,
        source: str,
        reference: str = "draft",
        note: str = "",
    ) -> SkillVersion:
        """提交候选技能到 Draft 区，绝不影响当前正在线上运行的 Verified 版本。"""
        rec = self._get_or_create_record(name)
        next_ver = (rec.versions[-1].version + 1) if rec.versions else 1
        known_names = set(self.records.keys())
        inferred_layer = infer_skill_layer(source, known_names)
        deps = extract_skill_dependencies(source, known_names)
        sv = SkillVersion(
            name=name,
            version=next_ver,
            state="draft",
            source=source.strip(),
            reference=reference,
            note=note,
            layer=inferred_layer,
            dependencies=deps,
        )
        inherited = rec.versions[-1].maintainer_notes if rec.versions else ""
        if inherited and sv.maintainer_notes not in inherited:
            sv.maintainer_notes = inherited + "\n\n" + sv.maintainer_notes
        elif inherited:
            sv.maintainer_notes = inherited
        if note:
            sv.maintainer_notes += f"\n\nHotfix / revision ({reference}):\n{note}"
        rec.versions.append(sv)
        rec.history.append(
            SkillLifecycleEvent(
                event="draft_created",
                version=next_ver,
                reference=reference,
                reason=note or "New candidate skill drafted",
            )
        )
        return sv

    def promote(
        self,
        name: str,
        version: int,
        gate_report: dict[str, Any] | None = None,
        reference: str = "replay_gate",
        regression_args: dict[str, Any] | None = None,
        regression_setup_code: str = "",
    ) -> SkillVersion:
        """通过 Replay Gate 后晋升为 Verified，并将旧的 Verified 版本归档为 Deprecated。"""
        rec = self.records.get(name)
        if rec is None:
            raise KeyError(f"Skill '{name}' not found in store.")
        target = self.get_version(name, version)
        if target is None:
            raise KeyError(f"Skill '{name}' v{version} not found.")

        prospective = {
            n: active.source for n in self.records
            if (active := self.get_active_verified(n)) is not None
        }
        prospective[name] = target.source
        _, cycles = topological_sort_skills(prospective)
        if cycles:
            raise ValueError(f"Circular skill dependency: {cycles}")
        if regression_args is not None:
            rec.regression_setups[json.dumps(regression_args, sort_keys=True)] = regression_setup_code
        # 将旧的 active Verified 版本安全降级为 Deprecated（保留快照以便回滚）
        if rec.active_version is not None and rec.active_version != version:
            prev = self.get_version(name, rec.active_version)
            if prev is not None and prev.state == "verified":
                prev.state = "deprecated"
                rec.history.append(
                    SkillLifecycleEvent(
                        event="deprecated",
                        version=prev.version,
                        reference=reference,
                        reason=f"Superseded by v{version}",
                    )
                )

        target.state = "verified"
        target.gate_passed = True
        if gate_report is not None:
            target.gate_report = gate_report
        rec.active_version = version
        rec.history.append(
            SkillLifecycleEvent(
                event="promoted",
                version=version,
                reference=reference,
                reason="Passed static AST quality gates and dynamic replay gate",
            )
        )

        # 保存本次通过的参数用例作为后续升级时的历史回归用例（去重，最多留 5 条）
        if regression_args is not None:
            if regression_args not in rec.regression_cases:
                rec.regression_cases.append(regression_args)
                rec.regression_cases = rec.regression_cases[-5:]

        return target

    def reject_draft(
        self,
        name: str,
        version: int,
        reason: str,
        gate_report: dict[str, Any] | None = None,
        reference: str = "replay_gate",
    ) -> SkillVersion:
        """门控未通过：将候选 Draft 归档为 Deprecated，保持原有 Verified 版本纹丝不动。"""
        rec = self.records.get(name)
        if rec is None:
            raise KeyError(f"Skill '{name}' not found in store.")
        target = self.get_version(name, version)
        if target is None:
            raise KeyError(f"Skill '{name}' v{version} not found.")

        target.state = "deprecated"
        target.gate_passed = False
        target.note = reason
        if gate_report is not None:
            target.gate_report = gate_report
        rec.history.append(
            SkillLifecycleEvent(
                event="rejected",
                version=version,
                reference=reference,
                reason=reason,
            )
        )
        return target

    def rollback(
        self,
        name: str,
        target_version: int | None = None,
        reason: str = "manual_rollback",
        reference: str = "rollback",
    ) -> SkillVersion:
        """一键回滚到指定历史版本（或最近一个通过门控的旧版本）。"""
        rec = self.records.get(name)
        if rec is None:
            raise KeyError(f"Skill '{name}' not found in store.")

        if target_version is None:
            # 自动寻找最近一个曾经通过门控且不是当前 active 的历史版本
            candidates = [
                v
                for v in reversed(rec.versions)
                if v.gate_passed and v.version != rec.active_version
            ]
            if not candidates:
                raise ValueError(f"No prior verified version available to rollback for '{name}'.")
            target = candidates[0]
        else:
            target = self.get_version(name, target_version)
            if target is None:
                raise KeyError(f"Skill '{name}' v{target_version} not found.")
            if not target.gate_passed:
                raise ValueError(
                    f"Cannot rollback '{name}' to v{target_version}: that version never passed Replay Gate."
                )

        prev_active = rec.active_version
        if prev_active is not None and prev_active != target.version:
            curr = self.get_version(name, prev_active)
            if curr is not None and curr.state == "verified":
                curr.state = "deprecated"
                rec.history.append(
                    SkillLifecycleEvent(
                        event="deprecated",
                        version=curr.version,
                        reference=reference,
                        reason=f"Rolled back to v{target.version}: {reason}",
                    )
                )

        target.state = "verified"
        rec.active_version = target.version
        rec.history.append(
            SkillLifecycleEvent(
                event="rollback",
                version=target.version,
                reference=reference,
                reason=f"Restored v{target.version} (from v{prev_active}): {reason}",
            )
        )
        return target

    def deprecate(self, name: str, reason: str, reference: str = "utility"):
        active = self.get_active_verified(name)
        if active is None:
            return
        active.state = "deprecated"
        self.records[name].active_version = None
        self.records[name].history.append(SkillLifecycleEvent(
            event="utility_deprecated", version=active.version, reference=reference, reason=reason,
        ))

    def get_dependents(self, name: str, include_drafts: bool = False) -> list[str]:
        """反查技能依赖 DAG：返回所有依赖 `name` 的上层技能名列表。"""
        reverse: dict[str, set[str]] = {}
        known_names = set(self.records)
        for other_name in sorted(self.records):
            chosen = self.get_active_verified(other_name)
            if chosen is None and include_drafts:
                latest = self.get_latest_version(other_name)
                chosen = latest if latest is not None and latest.state == "draft" else None
            if chosen is not None:
                for dependency in extract_skill_dependencies(chosen.source, known_names):
                    reverse.setdefault(dependency, set()).add(other_name)
        visited = {name}
        pending = [name]
        while pending:
            for dependent in sorted(reverse.get(pending.pop(), ())):
                if dependent not in visited:
                    visited.add(dependent)
                    pending.append(dependent)
        return sorted(visited - {name})

    def export_code(self, include_drafts: bool = False) -> str:
        """按 DAG 拓扑序（Atomic 在前、被依赖者在先）导出可供 KnowledgeBase 加载的合并源码。"""
        selected: dict[str, SkillVersion] = {}
        for name in self.records:
            chosen = self.get_active_verified(name)
            if chosen is None and include_drafts:
                latest = self.get_latest_version(name)
                if latest is not None and latest.state == "draft":
                    chosen = latest
            if chosen is not None:
                selected[name] = chosen
        if not selected:
            return ""
        ordered, cycles = topological_sort_skills(
            {k: v.source for k, v in selected.items()},
            explicit_layers={k: v.layer for k, v in selected.items()},
        )
        if cycles:
            raise ValueError(f"Circular skill dependency: {cycles}")
        final_order = ordered
        blocks = [selected[n].source.strip() for n in final_order]
        return "\n\n\n".join(blocks) + "\n"

    def import_knowledge_base(self, code: str, metadata: dict[str, Any] | None = None) -> None:
        """Import a validated current-format knowledge base."""
        validate_library_metadata(code, metadata or {})
        if not code.strip():
            return
        tree = ast.parse(code)
        lines = code.splitlines()
        fn_meta = (metadata or {}).get("functions", {})
        parsed_nodes = [
            node
            for node in tree.body
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
            and node.name not in self.records
        ]
        all_names = set(self.records.keys()) | {n.name for n in parsed_nodes}
        for node in parsed_nodes:
            src = "\n".join(lines[(node.lineno or 1) - 1 : (node.end_lineno or len(lines))])
            m = fn_meta.get(node.name, {})
            sv = self.submit_draft(node.name, src, reference="library_import")
            sv.layer = m["layer"]
            sv.dependencies = m["dependencies"]
            if int(m.get("test_count", 0)) > 0:
                self.promote(node.name, sv.version, reference="library_import")

    def to_dict(self) -> dict[str, Any]:
        counts = {"draft": 0, "verified": 0, "deprecated": 0}
        skills_out: dict[str, Any] = {}
        for name, rec in self.records.items():
            for v in rec.versions:
                counts[v.state] = counts.get(v.state, 0) + 1
            active_v = self.get_active_verified(name) or self.get_latest_version(name)
            skills_out[name] = {
                "name": rec.name,
                "active_version": rec.active_version,
                "active_state": "verified" if rec.active_version is not None else (
                    rec.versions[-1].state if rec.versions else "deprecated"
                ),
                "layer": active_v.layer if active_v is not None else "atomic",
                "dependencies": active_v.dependencies if active_v is not None else [],
                "versions": [asdict(v) for v in rec.versions],
                "history": [asdict(ev) for ev in rec.history],
                "regression_cases": rec.regression_cases,
                "regression_setups": rec.regression_setups,
            }
        return {"schema_version": SKILL_SCHEMA_VERSION, "counts": counts, "skills": skills_out}

    def save(self, store_dir: str | Path) -> None:
        """按 OpenViking 风格写入 draft/ verified/ deprecated/ 三目录源码文件与 registry.json。"""
        root = Path(store_dir)
        for sub in ("draft", "verified", "deprecated"):
            sub_dir = root / sub
            sub_dir.mkdir(parents=True, exist_ok=True)
            # 清理陈旧状态文件，确保文件系统与 registry 严格一致
            for stale in sub_dir.glob("*.py"):
                stale.unlink()

        for rec in self.records.values():
            for v in rec.versions:
                target_file = root / v.state / f"{v.name}_v{v.version}.py"
                target_file.write_text(v.source.strip() + "\n", encoding="utf-8")

        temporary_registry = root / "registry.json.tmp"
        temporary_registry.write_text(
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temporary_registry, root / "registry.json")

    @classmethod
    def load(cls, store_dir: str | Path) -> "VersionedSkillStore":
        reg_path = Path(store_dir) / "registry.json"
        if not reg_path.exists():
            raise ValueError(f"Skill registry is required: {reg_path}")
        raw = json.loads(reg_path.read_text(encoding="utf-8"))
        if raw.get("schema_version") != SKILL_SCHEMA_VERSION:
            raise ValueError("Unsupported skill registry format. Rebuild the library.")
        records: dict[str, SkillRecord] = {}
        for name, item in (raw.get("skills") or {}).items():
            for version in item["versions"]:
                if not {"layer", "dependencies", "caller_card", "maintainer_notes"} <= version.keys():
                    raise ValueError(f"Missing layered fields in skill '{name}'. Rebuild the library.")
                if version["layer"] not in ("atomic", "composite") or not isinstance(version["dependencies"], list):
                    raise ValueError(f"Invalid layered fields in skill '{name}'.")
            versions = [SkillVersion(**v) for v in item["versions"]]
            history = [SkillLifecycleEvent(**h) for h in item.get("history", [])]
            records[name] = SkillRecord(
                name=name,
                active_version=item.get("active_version"),
                versions=versions,
                history=history,
                regression_cases=item["regression_cases"],
                regression_setups=item["regression_setups"],
            )
        loaded = cls(records)
        loaded.export_code()
        return loaded
