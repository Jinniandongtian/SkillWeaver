import ast
import asyncio
import json
import unittest

import numpy as np

from skillweaver.evolution.novelty_gate import NoveltyGate, extract_ast_fingerprint
from skillweaver.evolution.replay_gate import ReplayCase, ReplayGate
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.knowledge_base.skill_card import infer_skill_layer


class IdenticalEncoder:
    def embed_texts(self, texts):
        return np.ones((len(texts), 1), dtype=np.float32)


def skill(source, known=()):
    fn = ast.parse(source).body[0]
    return {"name": fn.name, "source": source, "docstring": ast.get_docstring(fn),
            "args": {}, "layer": infer_skill_layer(source, known)}


OLD = 'async def old_skill(page, x: int):\n    """Read up to two rows."""\n    await page.goto("/")\n    return {"total": min(x, 2)}'
NEW = 'async def new_skill(page, x: int):\n    """Read requested rows."""\n    await page.goto("/")\n    return {"total": x}'


def evidence():
    return {
        "difference": "Read three rows instead of the previous two-row cap.",
        "args": {"x": 3},
        "setup_code": "async def setup(page):\n    await page.goto('/')",
        "baseline_code": "async def baseline(page):\n    return await old_skill(page, x=3)",
        "verifier_code": "async def verify(page, result):\n    return result['total'] == 3",
    }


class Page:
    async def goto(self, url):
        pass


async def execute(source, name, args):
    namespace = {}
    exec(source, namespace)
    try:
        output = await namespace[name](Page(), **args)
        return {"output": output, "exception": None, "recovery_count": 0}
    except Exception as exc:
        return {"output": None, "exception": str(exc), "recovery_count": 0}


class NoveltyCapabilityTests(unittest.TestCase):
    def test_dag_leaf_expansion_removes_intermediate_aliases(self):
        sources = {
            "prim_a": "async def prim_a(page):\n    return await page.get_by_role('main').inner_text()",
            "prim_b": "async def prim_b(page):\n    await page.get_by_role('button', name='Next').click()",
            "mid_a": "async def mid_a(page):\n    return await prim_a(page)",
            "mid_b": "async def mid_b(page):\n    return await prim_b(page)",
            "old": "async def old(page, x):\n    a = await prim_a(page)\n    await prim_b(page)\n    return [a,x]",
            "new": "async def new(page, x):\n    a = await mid_a(page)\n    await mid_b(page)\n    return [a,x]",
        }
        old_fp = extract_ast_fingerprint(ast.parse(sources["old"]).body[0], set(sources), sources)
        new_fp = extract_ast_fingerprint(ast.parse(sources["new"]).body[0], set(sources), sources)
        self.assertEqual(old_fp.op_tokens, new_fp.op_tokens)
        self.assertIn("prim:prim_a", new_fp.op_tokens)
        gate = NoveltyGate(dense_backend=IdenticalEncoder())
        decisions = gate.evaluate_module(sources["new"], [skill(src, set(sources)) for name, src in sources.items() if name != "new"])
        self.assertEqual(decisions[0].decision, "BLOCK_DUPLICATE")
        self.assertEqual(decisions[0].composition_bonus, 0.0)
        self.assertEqual(gate.dup_threshold, 0.65)

    def test_full_old_skill_capacity_does_not_allow_duplicate(self):
        source = 'async def full(page,a,b,c,d,e,f):\n    """Workflow. Layer: composite"""\n    await page.goto("/")\n    return [a,b,c,d,e,f]'
        candidate = source.replace("def full(", "def alias(")
        decision = NoveltyGate(dense_backend=IdenticalEncoder()).evaluate_module(candidate, [skill(source)])[0]
        self.assertEqual(decision.decision, "BLOCK_DUPLICATE")

    def test_low_similarity_requires_no_llm_review(self):
        class OrthogonalEncoder:
            def embed_texts(self, texts):
                return np.array([[1.0, 0.0] if "old_skill" in text else [0.0, 1.0]
                                 for text in texts], dtype=np.float32)

        async def run():
            gate = NoveltyGate(dense_backend=OrthogonalEncoder())
            decisions = gate.evaluate_module(NEW, [skill(OLD)])
            async def unavailable_lm(*args, **kwargs):
                self.fail("Low-similarity candidates must not call the reviewer.")
            return await gate.review_high_similarity(decisions, NEW, [skill(OLD)], unavailable_lm)

        self.assertEqual(asyncio.run(run())[0].decision, "ALLOW_NEW")

    def test_review_requires_difference_and_executable_case(self):
        async def run(valid):
            gate = NoveltyGate(dense_backend=IdenticalEncoder())
            decisions = gate.evaluate_module(NEW, [skill(OLD)])
            async def lm(*args, **kwargs):
                return {"review": json.dumps({"add": True, "rationale": "Remove row cap",
                                              "cases": [evidence()] if valid else []})}
            return await gate.review_high_similarity(decisions, NEW, [skill(OLD)], lm)
        self.assertFalse(asyncio.run(run(False))[0].passed)
        decision = asyncio.run(run(True))[0]
        self.assertEqual(decision.decision, "REQUIRE_REPLAY")
        self.assertTrue(decision.verification_cases)

    def test_replay_runs_candidate_and_old_solution_before_promotion(self):
        async def run(old_source=OLD, case=None):
            store = VersionedSkillStore()
            v = store.submit_draft("old_skill", old_source)
            store.promote("old_skill", v.version)
            draft = store.submit_draft("new_skill", NEW)
            report = await ReplayGate(run_type_check=False).evaluate_and_apply(
                store, "new_skill", draft.version, [ReplayCase("ordinary", {"x": 3})],
                execute, context_code=store.export_code(), novelty_cases=[case or evidence()]
            )
            return store, report
        store, report = asyncio.run(run())
        self.assertTrue(report.passed, report.reason)
        self.assertIn("novelty:0", [r.case_name for r in report.case_results])
        store, report = asyncio.run(run(OLD.replace("min(x, 2)", "x")))
        self.assertFalse(report.passed)
        self.assertIsNone(store.get_active_verified("new_skill"))
        bad = evidence()
        bad["setup_code"] = "async def setup(page):\n    raise RuntimeError('no fixture')"
        self.assertFalse(asyncio.run(run(case=bad))[1].passed)

    def test_batch_frozen_baseline_is_not_replaced_by_promoted_dependencies(self):
        async def run():
            store = VersionedSkillStore()
            old = store.submit_draft("old_skill", OLD)
            store.promote("old_skill", old.version)
            frozen = store.export_code()
            upgraded = store.submit_draft("old_skill", OLD.replace("min(x, 2)", "x"))
            store.promote("old_skill", upgraded.version)
            draft = store.submit_draft("new_skill", NEW)
            return await ReplayGate(run_type_check=False).evaluate_and_apply(
                store, "new_skill", draft.version, [ReplayCase("ordinary", {"x": 3})],
                execute, context_code=store.export_code(), novelty_cases=[evidence()],
                novelty_baseline_code=frozen,
            )
        self.assertTrue(asyncio.run(run()).passed)


class NoveltyPipelineTests(unittest.TestCase):
    def test_update_and_explore_execute_the_approved_evidence(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from skillweaver import explore as module
        from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

        async def run():
            kb = KnowledgeBase()
            kb._apply(OLD, "initial")
            kb.mark_all_as_tested()
            store = VersionedSkillStore()
            store.import_knowledge_base(kb.code, kb.metadata)
            reviewed = []

            async def lm(messages, **kwargs):
                if kwargs.get("key") == "novelty_capability_review":
                    reviewed.append(messages)
                    return {"review": json.dumps({
                        "add": True, "rationale": "Remove two-row cap", "cases": [evidence()]
                    })}
                return {"step_by_step_reasoning": "Remove cap", "python_code": NEW}

            state = SimpleNamespace(screenshot=None)
            browser = SimpleNamespace(
                observe=AsyncMock(return_value=state),
                active_page=SimpleNamespace(url="http://local/", goto=AsyncMock()),
                context=SimpleNamespace(tracing=SimpleNamespace(start=AsyncMock(), stop=AsyncMock())),
            )
            with tempfile.TemporaryDirectory() as directory:
                with patch.object(module, "_choose_explore_task", new=AsyncMock(return_value=({}, {"type": "explore", "task": "read 3 rows"}))), \
                     patch.object(module, "attempt_task", new=AsyncMock(return_value=([state], []))), \
                     patch.object(module, "codegen_trajectory_to_string", return_value="read three rows"), \
                     patch.object(module, "check_success_simple", new=AsyncMock(return_value={"success": True})), \
                     patch.object(module, "_generate_test_case_arguments", new=AsyncMock(return_value={"args": {"x": 3}})), \
                     patch.object(module, "make_playwright_replay_executor", return_value=execute), \
                     patch.object(module, "ReplayGate", side_effect=lambda **kw: ReplayGate(run_type_check=False, **kw)):
                    await module._run_explore_iteration(
                        store_dir=directory, iteration=0, browser=browser, agent_lm=lm,
                        success_check_lm=lm, api_synthesis_lm=lm, knowledge_base=kb,
                        explore_schedule="test_probability:0", is_live_website=False,
                        allow_recovery=False, allow_retrieval_module=False,
                        return_home_every_n_iterations=1, base_url="http://local/",
                        versioned_store=store, enable_replay_gate=True, replay_gate_max_repairs=0,
                        novelty_gate=NoveltyGate(dense_backend=IdenticalEncoder()),
                    )
                reports = json.loads((Path(directory) / "iter_0/replay_gate.json").read_text())
                self.assertTrue(any(c["case_name"] == "novelty:0" for r in reports for c in r.get("case_results", [])))
            self.assertEqual(len(reviewed), 1)
            self.assertIsNotNone(store.get_active_verified("new_skill"))
        asyncio.run(run())

    def test_review_approval_cannot_skip_replay_with_immediate_apply(self):
        from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

        async def run():
            kb = KnowledgeBase()
            kb._apply(OLD, "initial")
            kb.mark_all_as_tested()

            async def lm(messages, **kwargs):
                if kwargs.get("key") == "novelty_capability_review":
                    return {"review": json.dumps({"add": True, "rationale": "remove cap", "cases": [evidence()]})}
                return {"python_code": NEW}
            result = await kb.update(
                lm, {"type": "explore", "task": "read three"}, "history", "test",
                novelty_gate=NoveltyGate(dense_backend=IdenticalEncoder()), apply_immediately=True,
            )
            self.assertEqual(result["candidate_code"], "")
            self.assertNotIn("async def new_skill", kb.code)
        asyncio.run(run())
