import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from skillweaver.agent import codegen_do
from skillweaver.evolution.utility import SkillUtility, SkillTrace, UtilityConfig, active_trace
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.exploration.webshop_curriculum import WebShopTrainCurriculum
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase


def library(sources):
    kb = KnowledgeBase()
    kb._apply("\n\n".join(sources), "initial")
    kb.mark_all_as_tested()
    store = VersionedSkillStore()
    store.import_knowledge_base(kb.code, kb.metadata)
    return kb, store


def trace(name, exception=False, empty=False):
    return SkillTrace({name: 1}, {name: 30},
                      [{"name": name, "exception": exception, "empty": empty}])


class Encoder:
    def embed_texts(self, texts):
        return np.ones((len(texts), 1))


class SkillUtilityTests(unittest.TestCase):
    def test_actual_nested_calls_and_empty_receipts(self):
        async def run():
            kb, store = library([
                'async def prim_read(page):\n    """Read."""\n    return {"status": "not_found"}',
                'async def workflow(page):\n    """Read."""\n    return await prim_read(page)',
            ])
            telemetry = SkillTrace({"prim_read": 1, "workflow": 1})
            context = active_trace.set(telemetry)
            try:
                with tempfile.TemporaryDirectory() as directory:
                    result = await codegen_do(
                        SimpleNamespace(active_page=object()), kb,
                        'async def act(page):\n    if False:\n        await prim_read(page)\n    return await workflow(page)',
                        str(Path(directory) / "action.py"), [], False,
                    )
                self.assertIsNone(result["exception"])
                self.assertEqual([r["name"] for r in telemetry.calls], ["workflow", "prim_read"])
                self.assertTrue(all(r["empty"] for r in telemetry.calls))
            finally:
                active_trace.reset(context)
        asyncio.run(run())

    def test_paired_profile_tokens_and_reject_test_or_unpaired_baselines(self):
        with tempfile.TemporaryDirectory() as directory:
            utility = SkillUtility(Path(directory) / "utility.json", {"train_1"})
            usage = trace("skill")
            utility.record("one", "train_1", "train_val", usage, 1.0, 3, 1100,
                           {"task_id": "train_1", "split": "train_val", "reward": 0.5, "steps": 5, "tokens": 1000})
            profile = utility.profile("skill", 1)
            self.assertEqual(profile["delta_reward"], 0.5)
            self.assertEqual(profile["delta_steps"], -2)
            self.assertEqual(profile["delta_tokens"], 100)
            self.assertEqual(profile["net_token_savings"], -100)
            self.assertEqual(profile["adoption"], 1)
            self.assertIsNone(utility.profile("skill", 2)["delta_reward"])
            with self.assertRaises(ValueError):
                utility.record("bad", "test_1", "test", usage, 1, 1, 1)
            with self.assertRaises(ValueError):
                utility.record("bad", "train_1", "train_val", usage, 1, 1, 1,
                               {"task_id": "other", "split": "train_val"})
            utility.record("online", "train_1", "train_explore", trace("other"), None, 1, 20)
            self.assertIsNone(utility.profile("other", 1)["utility"])

    def test_poison_cascade_and_rollback_preserve_source_and_reset_sampling(self):
        kb, store = library([
            'async def prim_read(page):\n    """Read."""\n    return 1',
            'async def workflow(page):\n    """Read."""\n    return await prim_read(page)',
        ])
        with tempfile.TemporaryDirectory() as directory:
            utility = SkillUtility(Path(directory) / "utility.json", {"train"})
            for i in range(3):
                utility.record(str(i), "train", "train_explore", trace("prim_read", exception=True), None, 1, 10)
            batch = utility.prune(store, kb, periodic=False)[0]
            self.assertIsNone(store.get_active_verified("prim_read"))
            self.assertIsNone(store.get_active_verified("workflow"))
            self.assertEqual(kb.code, "")
            store.save(Path(directory) / "skill_store")
            self.assertTrue((Path(directory) / "skill_store/deprecated/prim_read_v1.py").exists())
            utility.restore_batch(store, kb, batch["id"])
            self.assertIsNotNone(store.get_active_verified("workflow"))
            self.assertEqual(utility.profile("prim_read", 1)["calls"], 0)
            self.assertEqual(utility.prune(store, kb, periodic=False), [])

    def test_zombie_dependency_protection_and_version_isolation(self):
        kb, store = library([
            'async def prim_read(page):\n    """Read."""\n    return 1',
            'async def workflow(page):\n    """Read."""\n    return await prim_read(page)',
        ])
        with tempfile.TemporaryDirectory() as directory:
            utility = SkillUtility(Path(directory) / "utility.json", {"train"})
            for i in range(8):
                utility.record(str(i), "train", "train_explore",
                               SkillTrace({"prim_read": 1}, {"prim_read": 10}), None, 1, 10)
            self.assertEqual(utility.prune(store, kb), [])
            changed = store.submit_draft("prim_read", store.get_active_verified("prim_read").source)
            store.promote("prim_read", changed.version)
            self.assertEqual(utility.profile("prim_read", 2)["exposures"], 0)

    def test_dominance_requires_matched_tasks_and_semantic_overlap(self):
        def run(shared):
            kb, store = library([
                'async def skill_a(page):\n    """Read product rows."""\n    return 1',
                'async def skill_b(page):\n    """Read product rows."""\n    return 1',
            ])
            with tempfile.TemporaryDirectory() as directory:
                ids = {f"t{i}" for i in range(6)}
                utility = SkillUtility(Path(directory) / "utility.json", ids, semantic_backend=Encoder())
                for name, reward, steps, tokens, offset in (
                    ("skill_a", 1.0, 1, 10, 0), ("skill_b", 0.2, 5, 100, 0 if shared else 3)
                ):
                    for i in range(3):
                        tid = f"t{i + offset}"
                        utility.record(f"{name}:{tid}", tid, "train_val", trace(name), reward, steps, tokens,
                                       {"task_id": tid, "split": "train_val", "reward": 0, "steps": 10, "tokens": 200})
                utility.prune(store, kb)
                return store.get_active_verified("skill_b")
        self.assertIsNone(run(True))
        self.assertIsNotNone(run(False))

    def test_validation_reservation_is_stable_and_never_dispatched(self):
        tasks = [{"task_id": f"train{i}", "split": "train", "reference_asin": f"ASIN{i}",
                  "instruction_text": f"Buy item {i}", "category": "general",
                  "query": "item", "goal_options": {}, "price_upper": 10} for i in range(30)]
        first = WebShopTrainCurriculum(tasks, [], seed=42)
        second = WebShopTrainCurriculum(list(reversed(tasks)), [], seed=42)
        ids = {row["task_id"] for row in first.reserve_validation(15)}
        self.assertEqual(ids, {row["task_id"] for row in second.reserve_validation(15)})
        dispatched = {first.next_curriculum_task().task_id for _ in range(40)}
        self.assertFalse(ids & dispatched)

    def test_formal_evaluation_refuses_self_healing(self):
        from eval_baseline import run_eval
        from eval_webshop import run_webshop_eval
        for operation in (
            run_eval("http://local", None, "offline", "unused", 1, enable_self_heal=True),
            run_webshop_eval("http://local", None, "offline", "unused", enable_self_heal=True),
        ):
            with self.assertRaisesRegex(ValueError, "read-only"):
                asyncio.run(operation)

class UtilityValidationIntegrationTests(unittest.TestCase):
    def test_paired_runner_uses_isolated_baseline_and_records_real_costs(self):
        from unittest.mock import AsyncMock, Mock, patch
        from skillweaver.exploration import utility_validation as module
        from skillweaver.util.perfmon import monitor

        async def run():
            kb, store = library(['async def prim_read(page):\n    """Read."""\n    return 1'])
            tasks = [{"task_id": f"t{i}", "split": "train", "instruction_text": "Buy matching item"} for i in range(3)]
            states = {}

            async def reset(browser, url, tid):
                browser.sid = str(len(states))
                states[browser.sid] = {"task_id": tid}
                return browser.sid

            curriculum = SimpleNamespace(validation_tasks=tasks, sync_browser_session=reset)

            async def browser(*args, **kwargs):
                return SimpleNamespace(close=AsyncMock())

            async def attempt(current, lm, task, **kwargs):
                usage = active_trace.get()
                with_skills = bool(kwargs["knowledge_base"].code)
                self.assertIsNone(kwargs["self_healer"])
                if with_skills:
                    usage.expose(kwargs["knowledge_base"].get_functions())
                    usage.calls.append({"name": "prim_read", "exception": False, "empty": False})
                monitor.log_token_usage("agent", "offline", 100 if with_skills else 200, 0)
                states[current.sid]["reward_breakdown"] = {"reward": 1 if with_skills else 0.5}
                return [], [{}] * (1 if with_skills else 2)

            def get(url, cookies, **kwargs):
                response = Mock()
                response.json.return_value = states[cookies["webshop_session"]]
                return response

            with tempfile.TemporaryDirectory() as directory:
                utility = SkillUtility(Path(directory) / "utility.json", {t["task_id"] for t in tasks})
                with patch.object(module, "make_browser", side_effect=browser),                      patch.object(module, "attempt_task", side_effect=attempt),                      patch.object(module.requests, "get", side_effect=get):
                    await module.run_utility_validation(
                        None, None, curriculum, store, kb, utility, "http://local", directory, 5
                    )
                profile = utility.profile("prim_read", 1)
                self.assertEqual(profile["delta_reward"], 0.5)
                self.assertEqual(profile["delta_tokens"], -100)
                self.assertEqual(profile["delta_steps"], -1)
                self.assertEqual(len(states), 6)
                self.assertEqual(profile["calls"], 3)
                self.assertTrue((Path(directory) / "kb_frozen_metadata.json").exists())
                self.assertIsNone(active_trace.get())
        asyncio.run(run())
