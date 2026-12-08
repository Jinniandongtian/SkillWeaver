"""Exploration-only skill telemetry, paired utility profiles and reversible pruning."""

from __future__ import annotations

import ast
import copy
import inspect
import json
import math
import os
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any
from uuid import uuid4

from skillweaver.knowledge_base.skill_card import topological_sort_skills

active_trace: ContextVar[SkillTrace | None] = ContextVar("skill_utility_trace", default=None)


def empty_receipt(value: Any) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (list, tuple, dict, set)) and len(value) == 0:
        return True
    if isinstance(value, dict):
        return (value.get("not_found") is True or value.get("found") is False
                or value.get("status") in ("not_found", "empty", "no_results"))
    return isinstance(value, str) and value.strip().lower() in ("not_found", "no_results", "none", "")



@dataclass
class SkillTrace:
    versions: dict[str, int]
    exposures: dict[str, int] = field(default_factory=dict)
    calls: list[dict] = field(default_factory=list)

    def expose(self, functions):
        import tiktoken
        from skillweaver.knowledge_base.knowledge_base import format_function_as_pretty_string
        encoding = tiktoken.get_encoding("cl100k_base")
        for fn in functions:
            if fn["name"] in self.versions:
                self.exposures[fn["name"]] = len(encoding.encode(format_function_as_pretty_string(fn)))

    def wrap(self, name, function):
        @wraps(function)
        async def tracked(*args, **kwargs):
            event = {"name": name, "exception": False, "empty": False}
            self.calls.append(event)
            try:
                result = await function(*args, **kwargs)
                event["empty"] = empty_receipt(result)
                return result
            except Exception:
                event["exception"] = True
                raise
        return tracked


def instrument_module(module, names):
    trace = active_trace.get()
    if trace is None:
        return
    for name in names:
        function = getattr(module, name, None)
        if inspect.iscoroutinefunction(function) and name in trace.versions:
            setattr(module, name, trace.wrap(name, function))


@dataclass
class UtilityConfig:
    reward_weight: float = 1.0
    health_weight: float = 0.2
    steps_weight: float = 0.1
    tokens_weight: float = 0.1
    step_scale: float = 10.0
    token_scale: float = 10000.0
    empty_penalty: float = 0.5
    dominance_similarity: float = 0.85
    minimum_calls: int = 3
    enable_toxic: bool = True
    enable_zombie: bool = True
    enable_dominance: bool = True

    def __post_init__(self):
        if any(not math.isfinite(value) or value < 0 for value in asdict(self).values()):
            raise ValueError("Utility weights and thresholds must be finite and nonnegative.")
        if not 0 <= self.dominance_similarity <= 1:
            raise ValueError("Dominance similarity must be in [0, 1].")
        if self.step_scale <= 0 or self.token_scale <= 0 or self.minimum_calls < 3:
            raise ValueError("Utility scales must be positive and minimum_calls must be >= 3.")


class SkillUtility:
    def __init__(self, path: str | Path, allowed_train_ids: set[str], config: UtilityConfig | None = None, semantic_backend=None, context: dict | None = None):
        self.path = Path(path)
        self.allowed = set(allowed_train_ids)
        self.config = config or UtilityConfig()
        self.context = context or {}
        self.semantic_backend = semantic_backend
        self.dominance_errors: list[str] = []
        self.records: dict[str, dict] = {}
        self.batches: list[dict] = []
        self.epochs: dict[str, int] = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text())
            if raw["allowed_train_ids"] != sorted(self.allowed):
                raise ValueError("Telemetry training manifest changed. Use a new exploration output directory.")
            if context is not None and raw["context"] != context:
                raise ValueError("Utility model/evaluation context changed. Use a new exploration directory.")
            self.context = raw["context"]
            if config is None:
                self.config = UtilityConfig(**raw["config"])
            self.records = raw["records"]
            self.batches = raw["pruning_batches"]
            self.epochs = raw["epochs"]

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "allowed_train_ids": sorted(self.allowed), "config": asdict(self.config), "context": self.context,
            "records": self.records, "pruning_batches": self.batches, "epochs": self.epochs,
        }, indent=2, ensure_ascii=False))
        os.replace(temporary, self.path)

    def record(self, event_id: str, task_id: str, split: str, trace: SkillTrace,
               reward: float | None, steps: int, tokens: int, baseline: dict | None = None):
        if split not in {"train_explore", "train_val"} or task_id not in self.allowed:
            raise ValueError("Utility telemetry accepts only the exploration training manifest, never test.")
        if (reward is not None and not 0 <= reward <= 1) or min(steps, tokens) < 0 or not all(math.isfinite(x) for x in (steps, tokens)):
            raise ValueError("Invalid utility outcome.")
        if not set(trace.exposures) <= set(trace.versions) or any(e["name"] not in trace.versions for e in trace.calls):
            raise ValueError("Telemetry references an unknown skill version.")
        if baseline is not None:
            if reward is None:
                raise ValueError("Paired utility needs a measured reward.")
            if baseline.get("task_id") != task_id or baseline.get("split") != split:
                raise ValueError("Baseline must be paired on the same training task and split.")
            if (not 0 <= baseline["reward"] <= 1 or min(baseline["steps"], baseline["tokens"]) < 0
                    or not all(math.isfinite(baseline[key]) for key in ("steps", "tokens"))):
                raise ValueError("Invalid baseline outcome.")
        if event_id in self.records:
            return
        self.records[event_id] = copy.deepcopy({
            "task_id": task_id, "split": split, "versions": trace.versions,
            "exposures": trace.exposures, "calls": trace.calls,
            "reward": reward, "steps": steps, "tokens": tokens, "baseline": baseline,
        })
        self.save()

    def profile(self, name: str, version: int) -> dict:
        cutoff = self.epochs.get(f"{name}@{version}", 0)
        rows = [row for row in list(self.records.values())[cutoff:] if row["versions"].get(name) == version]
        events = [event for row in rows for event in row["calls"] if event["name"] == name]
        called_rows = [row for row in rows if any(e["name"] == name for e in row["calls"])]
        paired = [row for row in called_rows if row["baseline"] is not None]
        calls = len(events)
        exposures = sum(name in row["exposures"] for row in rows)
        errors = sum(event["exception"] for event in events) / calls if calls else 0.0
        empties = sum(event["empty"] for event in events) / calls if calls else 0.0
        health = max(0.0, 1.0 - errors - self.config.empty_penalty * empties)
        result = {
            "version": version, "calls": calls, "exposures": exposures,
            "adoption": calls / exposures if exposures else None,
            "exception_rate": errors, "empty_rate": empties, "health": health,
            "paired_tasks": len(paired), "delta_reward": None, "delta_sr": None,
            "caller_card_tokens_estimated": sum(row["exposures"].get(name, 0) for row in rows),
            "step_savings": None, "net_token_savings": None,
            "delta_steps": None, "delta_tokens": None, "utility": None,
        }
        if paired:
            def mean(key, baseline=False):
                return sum((row["baseline"] if baseline else row)[key] for row in paired) / len(paired)
            dr = mean("reward") - mean("reward", True)
            ds = mean("steps") - mean("steps", True)
            dt = mean("tokens") - mean("tokens", True)
            # Total billed tokens already include Caller Card prompt overhead.
            # Decomposition: B0 - (total - card) - card == B0 - total.
            result.update(delta_reward=dr, delta_steps=ds, delta_tokens=dt,
                          step_savings=-ds, net_token_savings=-dt,
                          delta_sr=sum((row["reward"] >= 0.9999) - (row["baseline"]["reward"] >= 0.9999)
                                       for row in paired) / len(paired),
                          utility=self.config.reward_weight * dr + self.config.health_weight * health
                          - self.config.steps_weight * ds / self.config.step_scale
                          - self.config.tokens_weight * dt / self.config.token_scale)
        return result

    def _dominates(self, better: str, worse: str, versions: dict[str, int]) -> bool:
        # Compare only common validation tasks, never unrelated task distributions.
        def outcomes(name):
            grouped = {}
            cutoff = self.epochs.get(f"{name}@{versions[name]}", 0)
            for row in list(self.records.values())[cutoff:]:
                if (row["split"] == "train_val" and row["baseline"] is not None
                        and row["versions"].get(name) == versions[name]
                        and any(e["name"] == name for e in row["calls"])):
                    grouped.setdefault(row["task_id"], []).append(row)
            return grouped
        a, b = outcomes(better), outcomes(worse)
        shared = set(a) & set(b)
        if len(shared) < self.config.minimum_calls:
            return False
        def metrics(data):
            averaged = []
            for tid in sorted(shared):
                rows = data[tid]
                averaged.append((sum(r["reward"] >= 0.9999 for r in rows) / len(rows),
                                 sum(r["steps"] for r in rows) / len(rows),
                                 sum(r["tokens"] for r in rows) / len(rows)))
            return tuple(sum(row[i] for row in averaged) / len(averaged) for i in range(3))
        am, bm = metrics(a), metrics(b)
        return am[0] > bm[0] and am[1] < bm[1] and am[2] < bm[2]

    def prune(self, store, knowledge_base, *, periodic: bool = True) -> list[dict]:
        self.dominance_errors = []
        active = {name: v for name in store.records if (v := store.get_active_verified(name)) is not None}
        profiles = {name: self.profile(name, v.version) for name, v in active.items()}
        reasons = {}
        for name, profile in profiles.items():
            if self.config.enable_toxic and profile["calls"] >= self.config.minimum_calls and (
                profile["exception_rate"] > 0.4
                or (profile["delta_reward"] is not None and profile["delta_reward"] < -0.05)
            ):
                reasons[name] = "toxic"
            elif periodic and self.config.enable_zombie and profile["exposures"] >= 8 and profile["calls"] == 0 and not store.get_dependents(name):
                reasons[name] = "zombie"
        if periodic and self.config.enable_dominance:
            from skillweaver.retrieval.hybrid_router import FastEmbedDenseBackend
            backend = self.semantic_backend or FastEmbedDenseBackend()
            vectors = {}
            for a in sorted(active):
                for b in sorted(active):
                    if a == b or a in reasons or b in reasons or active[a].layer != active[b].layer:
                        continue
                    if a in store.get_dependents(b) or not self._dominates(a, b, {n: v.version for n, v in active.items()}):
                        continue
                    try:
                        import numpy as np
                        for name in (a, b):
                            if name not in vectors:
                                vector = backend.embed_texts([active[name].caller_card])[0]
                                norm = float(np.linalg.norm(vector))
                                vectors[name] = vector / norm if norm else vector
                        overlap = float(vectors[a] @ vectors[b])
                        if overlap >= self.config.dominance_similarity:
                            reasons[b] = f"dominated_by:{a}"
                    except (ValueError, RuntimeError, ImportError, OSError) as exc:
                        self.dominance_errors.append(f"Dominance comparison unavailable: {exc}")
        batches = []
        if reasons:
            affected = set(reasons)
            for name in reasons:
                affected.update(store.get_dependents(name))
            batch = {"id": uuid4().hex, "reason": reasons,
                     "versions": {name: active[name].version for name in sorted(affected)},
                     "status": "applied"}
            for name in sorted(affected):
                store.deprecate(name, reason=reasons.get(name, "dependency_deprecated"),
                                reference=f"utility:{batch['id']}")
            self.batches.append(batch)
            batches.append(batch)
            self.sync_knowledge_base(store, knowledge_base)
            self.save()
        report = {"profiles": profiles, "pruning_batches": batches, "dominance_errors": self.dominance_errors}
        self.path.with_name("utility_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
        return batches

    @staticmethod
    def sync_knowledge_base(store, kb):
        kb.code = store.export_code()
        kb.metadata["functions"] = {
            name: {"version": v.version, "test_count": 1, "references": [v.reference], "events": [],
                   "layer": v.layer, "dependencies": v.dependencies}
            for name in store.records if (v := store.get_active_verified(name)) is not None
        }
        kb.last_retrieval_trace = None
        kb.metadata["global_version"] += 1

    def restore_batch(self, store, kb, batch_id: str):
        batch = next(b for b in self.batches if b["id"] == batch_id)
        if batch["status"] == "restored":
            return
        for name, version in batch["versions"].items():
            target = store.get_version(name, version)
            if target is None or not target.gate_passed:
                raise ValueError("Pruning rollback target is missing or no longer verified.")
            active = store.get_active_verified(name)
            if active is not None and active.version != version:
                raise ValueError("A newer version is active. Refusing to overwrite it during pruning rollback.")
        sources = {name: store.get_version(name, version).source for name, version in batch["versions"].items()}
        order, cycles = topological_sort_skills(sources)
        if cycles:
            raise ValueError("Cannot restore a cyclic pruning batch.")
        for name in order:
            store.rollback(name, batch["versions"][name], reason="utility pruning rollback",
                           reference=f"utility_restore:{batch_id}")
        batch["status"] = "restored"
        for name, version in batch["versions"].items():
            self.epochs[f"{name}@{version}"] = len(self.records)
        self.sync_knowledge_base(store, kb)
        self.save()
        profiles = {
            name: self.profile(name, version.version) for name in store.records
            if (version := store.get_active_verified(name)) is not None
        }
        self.path.with_name("utility_report.json").write_text(json.dumps({
            "profiles": profiles, "pruning_batches": [], "restored_batch": batch_id,
        }, indent=2, ensure_ascii=False))


def main():
    import argparse
    from skillweaver.evolution.versioned_store import VersionedSkillStore
    from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

    parser = argparse.ArgumentParser(description="Rollback an exploration utility pruning batch.")
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--restore-batch", required=True)
    args = parser.parse_args()
    root = Path(args.run_dir)
    raw = json.loads((root / "utility_telemetry.json").read_text())
    utility = SkillUtility(root / "utility_telemetry.json", set(raw["allowed_train_ids"]))
    store = VersionedSkillStore.load(root / "skill_store")
    kb = KnowledgeBase()
    utility.restore_batch(store, kb, args.restore_batch)
    store.save(root / "skill_store")
    kb.save(str(root / "kb_frozen"))
    iterations = [p for p in root.glob("iter_*") if p.is_dir() and p.name[5:].isdigit()]
    if iterations:
        latest = max(iterations, key=lambda p: int(p.name[5:]))
        kb.save(str(latest / "kb_post"))


if __name__ == "__main__":
    main()
