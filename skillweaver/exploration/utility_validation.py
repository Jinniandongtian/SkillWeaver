"""Paired train-only utility checks. Called exclusively between exploration batches."""

import copy
import json
from pathlib import Path

import requests

from skillweaver.attempt_task import attempt_task
from skillweaver.environment import make_browser
from skillweaver.evolution.utility import SkillTrace, active_trace
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.util.perfmon import monitor


async def run_utility_validation(playwright, lm, curriculum, store, kb, utility,
                                 base_url: str, directory: str, round_id: int,
                                 max_steps: int = 12, retrieval_mode: str = "hybrid_rerank"):
    versions = {name: v.version for name in store.records
                if (v := store.get_active_verified(name)) is not None}
    if not versions:
        return
    frozen = KnowledgeBase(kb.code, copy.deepcopy(kb.metadata), kb.semantic_knowledge)
    # asyncio locks are not part of the evaluated model state.
    frozen.hide_unverified = True
    for item in curriculum.validation_tasks:
        tid = item["task_id"]
        if f"val:{round_id}:{tid}" in utility.records:
            continue
        if tid not in utility.allowed:
            raise ValueError("Validation task is outside the training manifest.")
        outcomes = {}
        # Reverse order every round to reduce systematic arm-order effects.
        for arm in (("b0", "skill") if round_id % 2 else ("skill", "b0")):
            monitor.start_iteration()
            trace = SkillTrace(versions if arm == "skill" else {})
            token = active_trace.set(trace)
            browser = None
            actions = []
            error = None
            target = Path(directory) / f"utility_round_{round_id}" / tid / arm
            try:
                browser = await make_browser(playwright, base_url, headless=True)
                sid = await curriculum.sync_browser_session(browser, base_url, tid)
                _, actions = await attempt_task(
                    browser, lm, {"type": "prod", "task": item["instruction_text"]},
                    max_steps=max_steps, knowledge_base=frozen if arm == "skill" else KnowledgeBase(),
                    store_dir=str(target), retrieval_mode=retrieval_mode,
                    terminal_url_patterns=["/done"], allow_recovery=False,
                    self_healer=None,
                )
                response = requests.get(f"{base_url.rstrip('/')}/__webshop/session/state",
                                        cookies={"webshop_session": sid}, timeout=5)
                response.raise_for_status()
                state = response.json()
                if state["task_id"] != tid:
                    raise ValueError("Validation session task changed.")
                reward = float((state.get("reward_breakdown") or {}).get("reward", 0.0))
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                reward = 0.0
            finally:
                active_trace.reset(token)
                if browser is not None:
                    try:
                        await browser.close()
                    except Exception as exc:
                        error = f"Browser cleanup failed: {exc}"
            tokens = sum(row["input_tokens"] + row["output_tokens"] for row in monitor.token_usages)
            outcome = {"task_id": tid, "split": "train_val", "reward": reward,
                       "steps": len(actions), "tokens": tokens, "error": error}
            outcomes[arm] = (outcome, trace)
            target.mkdir(parents=True, exist_ok=True)
            (target / "utility_outcome.json").write_text(json.dumps(outcome, indent=2))
        skill, trace = outcomes["skill"]
        baseline = outcomes["b0"][0]
        # Transport/setup failures are not evidence about a skill.
        if skill["error"] is None and baseline["error"] is None:
            utility.record(f"val:{round_id}:{tid}", tid, "train_val", trace,
                           skill["reward"], skill["steps"], skill["tokens"], baseline)
    utility.prune(store, kb, periodic=True)
    store.save(Path(directory) / "skill_store")
    kb.save(str(Path(directory) / "kb_frozen"))
    latest = Path(directory) / f"iter_{round_id - 1}"
    if latest.exists():
        kb.save(str(latest / "kb_post"))
