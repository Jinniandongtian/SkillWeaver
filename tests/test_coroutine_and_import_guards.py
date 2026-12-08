import ast
import json
import os
import tempfile
import unittest
import warnings

from skillweaver.agent import _extract_kb_skill_names, build_kv_cache_friendly_messages
from skillweaver.attempt_task import _dump_action_json
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.sanity_check_code import (
    find_unawaited_async_calls,
    sanity_check_codegen_code,
)
from skillweaver.util.code_formatting import fix_code_formatting
from skillweaver.util.deep_await import (
    close_unawaited_coroutines,
    deep_await,
    find_unawaited_coroutines,
)


class TestCoroutineAndJsonGuards(unittest.IsolatedAsyncioTestCase):
    async def test_deep_await_handles_tuple_and_nested_containers(self):
        async def fake_title():
            return "CLARKS Privo Mens Riker"

        async def fake_nested():
            return {"price": 39.99}

        payload = (fake_title(), {"meta": fake_nested(), "tags": [fake_title()]})
        awaits: list[str] = []
        result = await deep_await(payload, awaits)

        self.assertIsInstance(result, tuple)
        self.assertEqual(result[0], "CLARKS Privo Mens Riker")
        self.assertEqual(result[1]["meta"], {"price": 39.99})
        self.assertEqual(result[1]["tags"], ["CLARKS Privo Mens Riker"])
        self.assertEqual(
            awaits,
            ["retval[0]", "retval[1]['meta']", "retval[1]['tags'][0]"],
        )
        self.assertEqual(find_unawaited_coroutines(result), [])
        # Must now be strictly JSON-serializable
        json.dumps(result)

    async def test_deep_await_closes_remaining_coroutines_on_error(self):
        async def boom():
            raise ValueError("boom")

        async def untouched():
            return "never"

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            coro_tuple = (boom(), untouched())
            with self.assertRaises(ValueError):
                await deep_await(coro_tuple, [])
            del coro_tuple

        runtime_warns = [
            w for w in caught if issubclass(w.category, RuntimeWarning) and "never awaited" in str(w.message)
        ]
        self.assertEqual(runtime_warns, [])

    def test_close_and_find_unawaited_coroutines(self):
        async def sample():
            return 1

        c1 = sample()
        c2 = sample()
        nested = (c1, {"k": [c2]})
        paths = find_unawaited_coroutines(nested)
        self.assertEqual(paths, ["retval[0]", "retval[1]['k'][0]"])
        closed = close_unawaited_coroutines(nested)
        self.assertEqual(closed, 2)

    def test_static_ast_catches_unawaited_return_and_bare_calls_without_false_positives(self):
        kb_async = {"prim_read_item_tab_text", "prim_click_buy_now"}

        # Exact ws_p1k_0305 bug: unawaited page.title() inside returned tuple
        bad_return = """
async def act(page):
    return page.title(), await prim_read_item_tab_text(page, "Description")
"""
        errs = find_unawaited_async_calls(ast.parse(bad_return), kb_async)
        self.assertEqual(len(errs), 1)
        self.assertIn("page.title(...)", errs[0])

        # Unawaited KB skill as bare statement and inside dict literal
        bad_bare_and_dict = """
async def act(page):
    prim_click_buy_now(page)
    return {"tab": prim_read_item_tab_text(page, "Features")}
"""
        errs2 = find_unawaited_async_calls(ast.parse(bad_bare_and_dict), kb_async)
        self.assertEqual(len(errs2), 2)

        # Valid patterns must produce ZERO false positives
        valid_code = """
import asyncio
async def act(page):
    t = page.title()
    vals = await asyncio.gather(t, page.content())
    tab = await prim_read_item_tab_text(page, "Features")
    return await page.title(), vals, tab
"""
        self.assertEqual(find_unawaited_async_calls(ast.parse(valid_code), kb_async), [])

    def test_dump_action_json_falls_back_with_warning_and_never_crashes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ok_path = os.path.join(tmpdir, "000_action.json")
            ok_action = {"python_code": "async def act(page):\n    return 1", "result": {"output": {"ok": True}, "warnings": []}}
            _dump_action_json(ok_path, ok_action)
            self.assertNotIn("serialization_warning", ok_action)
            with open(ok_path, encoding="utf-8") as f:
                loaded_ok = json.load(f)
            self.assertEqual(loaded_ok["result"]["output"], {"ok": True})

            bad_path = os.path.join(tmpdir, "001_action.json")
            bad_action = {
                "python_code": "async def act(page):\n    return {1, 2}",
                "result": {"output": ({1, 2}, object()), "warnings": []},
            }
            _dump_action_json(bad_path, bad_action)
            self.assertIn("serialization_warning", bad_action)
            self.assertTrue(any("Non-JSON-serializable" in w for w in bad_action["result"]["warnings"]))
            with open(bad_path, encoding="utf-8") as f:
                loaded_bad = json.load(f)
            self.assertIn("serialization_warning", loaded_bad)
            self.assertIsInstance(loaded_bad["result"]["output"], list)


class TestRedundantSkillImportGuards(unittest.TestCase):
    def test_fix_code_formatting_strips_redundant_skill_imports(self):
        skills = {"inspect_matching_items", "prim_click_buy_now"}

        # Exact ws_p1k_0302 failure pattern
        raw_top = """import inspect_matching_items

async def act(page):
    return await inspect_matching_items(page, "shoes", 40.0, [], [])
"""
        fixed = fix_code_formatting(raw_top, known_skill_names=skills)
        self.assertNotIn("import inspect_matching_items", fixed)
        self.assertIn("await inspect_matching_items(", fixed)

        # Mixed import keeps stdlib module and removes only known skill
        raw_mixed = """import asyncio, inspect_matching_items
from skills import inspect_matching_items, prim_click_buy_now

async def act(page):
    await asyncio.sleep(0.1)
    return await prim_click_buy_now(page)
"""
        fixed_mixed = fix_code_formatting(raw_mixed, known_skill_names=skills)
        self.assertIn("import asyncio", fixed_mixed)
        self.assertNotIn("import inspect_matching_items", fixed_mixed)
        self.assertNotIn("from skills import", fixed_mixed)

        # Aliased import is preserved so local alias references don't break
        raw_aliased = """import inspect_matching_items as imi

async def act(page):
    return await imi(page, "shoes", 40.0, [], [])
"""
        fixed_aliased = fix_code_formatting(raw_aliased, known_skill_names=skills)
        self.assertIn("import inspect_matching_items as imi", fixed_aliased)

    def test_stripped_skill_import_passes_sanity_check_and_pyright(self):
        kb_code = """
async def inspect_matching_items(page, query: str, max_price: float):
    return {"status": "ok", "query": query, "max_price": max_price}
"""
        kb = KnowledgeBase(code=kb_code)
        known = _extract_kb_skill_names(kb, as_reference_only=False)
        self.assertEqual(known, {"inspect_matching_items"})

        raw = """import inspect_matching_items

async def act(page):
    return await inspect_matching_items(page, "shoes", 40.0)
"""
        formatted = fix_code_formatting(raw, known_skill_names=known)
        errors = sanity_check_codegen_code(formatted, [], kb, as_reference_only=False)
        self.assertEqual(errors, [])

    def test_kv_cache_prompt_explicitly_forbids_skill_imports(self):
        class _DummyState:
            url = "http://127.0.0.1:8003/"
            title = "WebShop"
            screenshot = None

            def get_axtree_string(self):
                return "RootWebArea 'WebShop'"

        class _DummyLM:
            def image_url_content_piece(self, _img):
                return {"type": "text", "text": "<img/>"}

        msgs = build_kv_cache_friendly_messages(
            lm=_DummyLM(),  # type: ignore[arg-type]
            states=[_DummyState()],  # type: ignore[list-item]
            actions=[],
            task="Buy shoes",
            disabled_function_names=[],
            visible_functions_string="async def inspect_matching_items(page): ...",
            is_eval_task=True,
            as_reference_only=False,
        )
        prefix = msgs[1]["content"]
        self.assertIn("ALREADY pre-imported in global scope", prefix)
        self.assertIn("NEVER write `import <skill_name>`", prefix)


if __name__ == "__main__":
    unittest.main()
