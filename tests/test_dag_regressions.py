import ast
import asyncio
import copy
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skillweaver.evolution.replay_gate import ReplayCase, ReplayGate, make_playwright_replay_executor
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase, load_knowledge_base
from skillweaver.knowledge_base.skill_card import check_layered_budget, topological_sort_skills


PRIM = 'async def prim_read(page):\n    """Read."""\n    await page.goto("/")\n    return [{"price": 1}]'
MIDDLE = 'async def middle(page):\n    """Read rows."""\n    return await prim_read(page)'
TOP = 'async def top(page):\n    """Read price."""\n    rows = await middle(page)\n    return rows[0]["price"]'


class Page:
    ready = False

    async def goto(self, url):
        self.ready = True


async def execute(source, name, kwargs):
    namespace = {}
    exec(source, namespace)
    try:
        return {"output": await namespace[name](Page(), **kwargs), "exception": None, "recovery_count": 0}
    except Exception as exc:
        return {"output": None, "exception": str(exc), "recovery_count": 0}


class DAGRegressionTests(unittest.TestCase):
    def test_transitive_regression_preserves_baseline(self):
        store = VersionedSkillStore()
        for name, source in (("prim_read", PRIM), ("middle", MIDDLE), ("top", TOP)):
            version = store.submit_draft(name, source)
            store.promote(name, version.version, regression_args={} if name == "top" else None)
        self.assertEqual(store.get_dependents("prim_read"), ["middle", "top"])
        bad = store.submit_draft("prim_read", PRIM.replace('[{"price": 1}]', '["broken"]'))
        report = asyncio.run(ReplayGate(run_type_check=False).evaluate_and_apply(
            store, "prim_read", bad.version, [ReplayCase("new", {})], execute, store.export_code()
        ))
        self.assertFalse(report.passed)
        self.assertEqual(store.get_active_verified("prim_read").version, 1)

    def test_cycles_do_not_mutate_library(self):
        kb = KnowledgeBase()
        kb._apply(PRIM, "initial")
        before = (kb.code, copy.deepcopy(kb.metadata))
        with self.assertRaisesRegex(ValueError, "Circular"):
            kb._apply('async def prim_read(page):\n    return await prim_read(page)', "bad")
        self.assertEqual((kb.code, kb.metadata), before)
        self.assertEqual(topological_sort_skills({"self": "async def self(page):\n    return await self(page)"})[1], ["self"])

    def test_dom_budget_cannot_be_bypassed_by_equal_line_count(self):
        old = ast.parse('async def flow(page):\n    pass\n    await page.click("a")\n    await page.click("b")\n    return 1').body[0]
        new = ast.parse('async def flow(page):\n    await page.click("c")\n    await page.click("a")\n    await page.click("b")\n    return 1').body[0]
        self.assertTrue(check_layered_budget(new, "composite", previous=old))

    def test_setup_is_persisted_and_replayed(self):
        source = 'async def prim_check(page):\n    """Check."""\n    return {"ok": page.ready}'
        setup = 'async def setup(page):\n    await page.goto("/item")'
        store = VersionedSkillStore()
        first = store.submit_draft("prim_check", source)
        report = asyncio.run(ReplayGate(run_type_check=False).evaluate_and_apply(
            store, "prim_check", first.version, [ReplayCase("new", {}, setup_code=setup)], execute
        ))
        self.assertTrue(report.passed, report.reason)
        with tempfile.TemporaryDirectory() as directory:
            store.save(directory)
            restored = VersionedSkillStore.load(directory)
        second = restored.submit_draft("prim_check", source)
        report = asyncio.run(ReplayGate(run_type_check=False).evaluate_and_apply(
            restored, "prim_check", second.version, [], execute, restored.export_code()
        ))
        self.assertTrue(report.passed, report.reason)

    def test_only_current_disk_format_loads(self):
        kb = KnowledgeBase()
        kb._apply(PRIM, "initial")
        with tempfile.TemporaryDirectory() as directory:
            prefix = str(Path(directory) / "kb")
            kb.save(prefix)
            self.assertEqual(load_knowledge_base(prefix).code, kb.code)
            path = Path(prefix + "_metadata.json")
            metadata = json.loads(path.read_text())
            metadata.pop("schema_version")
            path.write_text(json.dumps(metadata))
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                load_knowledge_base(prefix)
            store = VersionedSkillStore()
            store.save(directory)
            registry = Path(directory) / "registry.json"
            raw = json.loads(registry.read_text())
            raw.pop("schema_version")
            registry.write_text(json.dumps(raw))
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                VersionedSkillStore.load(directory)


class ExploreBatchIntegrationTests(unittest.TestCase):
    def test_reversed_batch_and_failed_dependency_through_explore_entry(self):
        from skillweaver import explore as module

        async def run(fail):
            kb = KnowledgeBase()
            store = VersionedSkillStore()
            atomic = (
                'async def prim_local(page):\n'
                '    """Read current page. Layer: atomic"""\n'
                f'    return {{"ok": {not fail!r}}}\n'
            )
            composite = (
                'async def workflow(page):\n'
                '    """Read details. Layer: composite"""\n'
                '    await page.goto("/detail")\n'
                '    return await prim_local(page)\n'
            )
            state = SimpleNamespace(screenshot=None)
            browser = SimpleNamespace(
                observe=AsyncMock(return_value=state),
                active_page=SimpleNamespace(url="http://local/", goto=AsyncMock()),
                context=SimpleNamespace(tracing=SimpleNamespace(start=AsyncMock(), stop=AsyncMock())),
            )
            kb.update = AsyncMock(return_value={"candidate_code": composite + "\n" + atomic})
            lm = AsyncMock(return_value={"setup_code": 'async def setup(page):\n    await page.goto("/detail")'})
            with tempfile.TemporaryDirectory() as directory:
                with patch.object(module, "_choose_explore_task", new=AsyncMock(return_value=({}, {"type": "explore", "task": "read details"}))), \
                     patch.object(module, "attempt_task", new=AsyncMock(return_value=([state], []))), \
                     patch.object(module, "codegen_trajectory_to_string", return_value="visited detail page"), \
                     patch.object(module, "check_success_simple", new=AsyncMock(return_value={"success": True})), \
                     patch.object(module, "make_playwright_replay_executor", return_value=execute), \
                     patch.object(module, "ReplayGate", side_effect=lambda **kw: ReplayGate(run_type_check=False, **kw)):
                    await module._run_explore_iteration(
                        store_dir=directory, iteration=0, browser=browser, agent_lm=lm,
                        success_check_lm=lm, api_synthesis_lm=lm, knowledge_base=kb,
                        explore_schedule="test_probability:0", is_live_website=False,
                        allow_recovery=False, allow_retrieval_module=False,
                        return_home_every_n_iterations=1, base_url="http://local/",
                        versioned_store=store, enable_replay_gate=True, replay_gate_max_repairs=0,
                    )
                if fail:
                    self.assertIsNone(store.get_active_verified("workflow"))
                    reports = json.loads((Path(directory) / "iter_0/replay_gate.json").read_text())
                    self.assertTrue(any(r.get("reason") == "A candidate dependency was rejected." for r in reports))
                else:
                    self.assertIsNotNone(store.get_active_verified("workflow"))
                    self.assertIsNotNone(store.get_active_verified("prim_local"))
                    self.assertTrue(store.records["prim_local"].regression_setups)
                    self.assertTrue(kb.is_tested("workflow"))

        asyncio.run(run(False))
        asyncio.run(run(True))


class ReplayAndFormatEntryTests(unittest.TestCase):
    def test_real_replay_executor_restores_page_precondition(self):
        class BrowserPage:
            ready = False

            async def goto(self, url, **kwargs):
                self.ready = url == "http://local/item"

        page = BrowserPage()
        store = VersionedSkillStore()
        source = 'async def prim_current(page):\n    """Read item page."""\n    return {"ok": page.ready}'
        draft = store.submit_draft("prim_current", source)
        executor = make_playwright_replay_executor(page, base_url="http://local/")
        case = ReplayCase("item", {}, setup_code='async def setup(page):\n    await page.goto("http://local/item")')
        report = asyncio.run(ReplayGate(run_type_check=False).evaluate_and_apply(
            store, "prim_current", draft.version, [case], executor
        ))
        self.assertTrue(report.passed, report.reason)

    def test_evaluators_reject_old_library_before_network_or_model_calls(self):
        from eval_baseline import run_eval
        from eval_webshop import run_webshop_eval

        with tempfile.TemporaryDirectory() as directory:
            prefix = str(Path(directory) / "old")
            Path(prefix + "_code.py").write_text(PRIM)
            Path(prefix + "_metadata.json").write_text('{"functions":{}}')
            for module_name, operation in (
                ("eval_baseline", run_eval("http://local", prefix, "offline", directory, max_steps=1)),
                ("eval_webshop", run_webshop_eval("http://local", prefix, "offline", directory)),
            ):
                with patch(module_name + ".requests.get") as get, patch(module_name + ".LM") as lm:
                    with self.assertRaisesRegex(ValueError, "Unsupported"):
                        asyncio.run(operation)
                    get.assert_not_called()
                    lm.assert_not_called()
