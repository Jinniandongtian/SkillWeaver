import tempfile
import unittest

from skillweaver.agent import (
    build_kv_cache_friendly_messages,
    build_tool_calling_messages,
)
from skillweaver.execution.tool_dispatcher import ToolDispatcher
from skillweaver.execution.working_memory import TaskWorkingMemory
from skillweaver.exploration.loop_guard import LoopGuard
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase


class _DummyState:
    def __init__(self, url="http://127.0.0.1:8003/", title="WebShop", ax="RootWebArea 'WebShop'"):
        self.url = url
        self.title = title
        self._ax = ax
        self.screenshot = None

    def get_axtree_string(self):
        return self._ax


class _DummyLM:
    def image_url_content_piece(self, _img):
        return {"type": "text", "text": "<img/>"}


class TestTaskWorkingMemory(unittest.IsolatedAsyncioTestCase):
    def test_layer1_and_layer2_fc_streak_warning_cooldown_and_recovery(self):
        wm = TaskWorkingMemory(
            known_skill_names={"inspect_matching_items", "prim_search_products", "prim_open_search_result"},
            warn_streak=2,
            cooldown_streak=3,
            cooldown_steps=2,
        )
        # Empty on Step 0 (0 extra prompt tokens)
        self.assertEqual(wm.format_prompt_block(), "")

        def _make_fc_fail(query: str, asin: str, status: str, price: float | None = None):
            out = {"status": status, "query": query, "asin": asin, "url": f"http://127.0.0.1:8003/item/{asin}"}
            if price is not None:
                out["price_value"] = price
            return {
                "tool_calls": [
                    {"id": f"call_{asin}", "name": "inspect_matching_items", "arguments": {"query": query}}
                ],
                "tool_results": [
                    {
                        "tool_call_id": f"call_{asin}",
                        "name": "inspect_matching_items",
                        "receipt_class": "incomplete" if status == "options_required" else "failure",
                        "validation_error": "",
                        "execution_result": {"output": out, "exception": None, "stdout": "", "warnings": []},
                    }
                ],
                "result": {"output": out, "exception": None, "stdout": "", "warnings": []},
            }

        # Step 0: 1st failure -> tracked, no warning/cooldown yet
        u0 = wm.observe_action(step=0, action=_make_fc_fail("sandals grey", "B001", "options_required"), relative_url="/item/B001")
        self.assertTrue(u0.is_semantic_failure)
        self.assertIn("WorkingMemory Guidance", u0.escalation_warning or "")
        self.assertEqual(wm.active_cooldown_skills(), {})

        # Step 1: 2nd consecutive failure -> strategy warning
        u1 = wm.observe_action(step=1, action=_make_fc_fail("men sandals", "B002", "no_match"), relative_url="/item/B002")
        self.assertIsNotNone(u1.escalation_warning)
        self.assertIn("Strategy Warning", u1.escalation_warning or "")
        self.assertEqual(wm.active_cooldown_skills(), {})

        # Step 2: 3rd consecutive failure -> cooldown activated for 2 steps
        u2 = wm.observe_action(step=2, action=_make_fc_fail("rubber sandals", "B003", "out_of_budget", price=65.0), relative_url="/item/B003")
        self.assertEqual(u2.newly_cooled_down, ["inspect_matching_items"])
        self.assertIn("inspect_matching_items", wm.active_cooldown_skills())
        self.assertEqual(wm.cooldown_remaining["inspect_matching_items"], 2)

        block = wm.format_prompt_block()
        self.assertIn("WORKING MEMORY", block)
        self.assertIn("sandals grey", block)
        self.assertIn("B003 (out_of_budget, $65.00)", block)
        self.assertIn("ON COOLDOWN", block)

        # Step 3: Spamming cooled-down skill MUST NOT decrement cooldown
        spam_action = {
            "tool_calls": [{"id": "call_spam", "name": "inspect_matching_items", "arguments": {"query": "sandals"}}],
            "tool_results": [
                {
                    "tool_call_id": "call_spam",
                    "name": "inspect_matching_items",
                    "receipt_class": "invalid",
                    "validation_error": "ValueError: Skill `inspect_matching_items` failed 3 times... cooldown",
                    "execution_result": {"output": None, "exception": {"type": "ToolValidationError", "args": ["cooldown"]}},
                }
            ],
            "result": {"output": None, "exception": {"type": "ToolValidationError", "args": ["cooldown"]}},
        }
        wm.observe_action(step=3, action=spam_action, relative_url="/item/B003")
        self.assertEqual(wm.cooldown_remaining["inspect_matching_items"], 2)

        # Step 4 & Step 5: Switching to atomic primitive decrements cooldown 2 -> 1 -> expired & streak reset
        ok_atomic = {
            "tool_calls": [{"id": "call_p1", "name": "prim_search_products", "arguments": {"query": "sandals"}}],
            "tool_results": [
                {
                    "tool_call_id": "call_p1",
                    "name": "prim_search_products",
                    "receipt_class": "success",
                    "validation_error": "",
                    "execution_result": {"output": {"status": "ok", "query": "sandals", "results": ["B004"]}, "exception": None},
                }
            ],
            "result": {"output": {"status": "ok", "query": "sandals", "results": ["B004"]}, "exception": None},
        }
        wm.observe_action(step=4, action=ok_atomic, relative_url="/search_results?q=sandals")
        self.assertEqual(wm.cooldown_remaining["inspect_matching_items"], 1)

        wm.observe_action(step=5, action=ok_atomic, relative_url="/search_results?q=sandals")
        self.assertEqual(wm.active_cooldown_skills(), {})
        self.assertEqual(wm.skill_fail_streaks["inspect_matching_items"], 0)

        # Layer 3: RL features check
        feats = wm.to_rl_features(step=5, current_url="/search_results?q=sandals")
        self.assertEqual(feats["step_idx"], 5.0)
        self.assertEqual(feats["visited_entities_count"], 3.0)
        self.assertEqual(feats["rejected_entities_count"], 2.0)
        self.assertEqual(feats["on_search_page"], 1.0)
        self.assertEqual(feats["active_cooldown_count"], 0.0)

    def test_codegen_mode_ast_extraction_and_back_to_search_pitfall(self):
        wm = TaskWorkingMemory(known_skill_names={"inspect_matching_items", "prim_search_products"})
        action = {
            "python_code": 'async def act(page):\n    return await inspect_matching_items(page, query="dry skin lotion", max_price=20.0)',
            "result": {
                "output": None,
                "exception": {
                    "type": "Error",
                    "args": ['Locator.click: Error: strict mode violation: get_by_role("link", name="Back to Search") resolved to 2 elements'],
                },
            },
        }
        u = wm.observe_action(step=0, action=action, relative_url="/item/B09BWQZ68V?q=dry+skin+lotion")
        self.assertEqual(u.primary_skill, "inspect_matching_items")
        self.assertTrue(u.is_semantic_failure)
        block = wm.format_prompt_block()
        self.assertIn("dry skin lotion", block)
        self.assertIn("B09BWQZ68V", block)
        self.assertIn("strict mode violation", block)

    async def test_tool_dispatcher_blocks_cooldown_while_keeping_tools_schema_frozen(self):
        kb_code = """
async def inspect_matching_items(page, query: str):
    '''Search and inspect items.'''
    return {"status": "ok", "query": query}

async def prim_search_products(page, query: str):
    '''Search products.'''
    return {"status": "ok", "query": query}
"""
        kb = KnowledgeBase(code=kb_code)
        kb.mark_all_as_tested()
        visible = kb.get_functions()

        with tempfile.TemporaryDirectory() as tmpdir:
            d_normal = ToolDispatcher(
                browser=None,
                knowledge_base=kb,
                visible_functions=visible,
                disabled_function_names=[],
                store_dir=tmpdir,
            )
            d_cooled = ToolDispatcher(
                browser=None,
                knowledge_base=kb,
                visible_functions=visible,
                disabled_function_names=[],
                store_dir=tmpdir,
                cooldown_skills={
                    "inspect_matching_items": "Skill `inspect_matching_items` is on cooldown; use prim_search_products."
                },
            )
            # CRITICAL KV-CACHE INVARIANT: tools() schema must be identical even during cooldown!
            self.assertEqual(d_normal.tools(), d_cooled.tools())

            # Direct FC call to cooled-down skill is rejected with clear cooldown error
            res = await d_cooled.dispatch(
                {"id": "c1", "name": "inspect_matching_items", "arguments": {"query": "shoes"}}
            )
            self.assertIn("cooldown", res.validation_error.lower())

            # Fallback execute_playwright_code calling cooled-down skill is also blocked
            res_fb = await d_cooled.dispatch(
                {
                    "id": "c2",
                    "name": "execute_playwright_code",
                    "arguments": {
                        "reasoning": "try again",
                        "python_code": 'async def act(page):\n    return await inspect_matching_items(page, query="shoes")',
                    },
                }
            )
            self.assertIn("cooldown", res_fb.validation_error.lower())

    def test_kv_cache_prefix_unchanged_with_working_memory_in_both_modes(self):
        lm = _DummyLM()
        states = [_DummyState("http://127.0.0.1:8003/", "Search"), _DummyState("http://127.0.0.1:8003/item/B1", "Item")]
        fc_actions = [
            {
                "step_by_step_reasoning": "Search",
                "python_code": 'async def act(page):\n    return await inspect_matching_items(page, query="x")',
                "terminate_with_result": "",
                "tool_calls": [{"id": "c1", "name": "inspect_matching_items", "arguments": {"query": "x"}}],
                "tool_results": [{"tool_call_id": "c1", "name": "inspect_matching_items", "receipt_class": "failure", "execution_result": {"output": {"status": "no_match"}}}],
                "result": {"output": {"status": "no_match"}, "exception": None, "stdout": "", "warnings": [], "recovery_results": []},
            }
        ]
        wm_text = "=== WORKING MEMORY ===\n- Tried queries (1): \"x\" (no_match)"

        # Function Calling mode: all messages before the last user message stay byte-identical
        m_fc_0 = build_tool_calling_messages(lm, states, fc_actions, "Buy X", working_memory_text="")
        m_fc_1 = build_tool_calling_messages(lm, states, fc_actions, "Buy X", working_memory_text=wm_text)
        self.assertEqual(m_fc_0[:-1], m_fc_1[:-1])
        self.assertIn("WORKING MEMORY", m_fc_1[-1]["content"][0]["text"])

        # CodeGen KV-Cache mode: all messages before the last user message stay byte-identical
        m_cg_0 = build_kv_cache_friendly_messages(lm, states, fc_actions, "Buy X", [], "skills", True, False, working_memory_text="")
        m_cg_1 = build_kv_cache_friendly_messages(lm, states, fc_actions, "Buy X", [], "skills", True, False, working_memory_text=wm_text)
        self.assertEqual(m_cg_0[:-1], m_cg_1[:-1])
        self.assertIn("WORKING MEMORY", m_cg_1[-1]["content"][0]["text"])

    def test_loop_guard_catches_semantic_failure_streak_across_changing_urls(self):
        lg = LoopGuard(warn_after=2, abort_after=3, semantic_warn_after=2, semantic_abort_after=4)
        lg.reset_initial_state("/", "Home")

        d0 = lg.observe_step(0, "call(1)", "/item/B1", "Item 1", semantic_failure_signature="inspect:no_match")
        self.assertEqual(d0.status, "ok")
        self.assertEqual(d0.semantic_failure_streak, 1)

        d1 = lg.observe_step(1, "call(2)", "/item/B2", "Item 2", semantic_failure_signature="inspect:no_match")
        self.assertEqual(d1.status, "warn")
        self.assertIn("Semantic Warning", d1.warning_message or "")

        d2 = lg.observe_step(2, "call(3)", "/item/B3", "Item 3", semantic_failure_signature="inspect:options_required")
        self.assertEqual(d2.status, "warn")

        d3 = lg.observe_step(3, "call(4)", "/item/B4", "Item 4", semantic_failure_signature="inspect:no_match")
        self.assertEqual(d3.status, "abort")
        self.assertIn("semantic_failure_streak=4", d3.abort_reason or "")


class TestWorkingMemoryProgressRegressions(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def action(output=None, exception=None):
        return {
            "python_code": "async def act(page):\n    await prim_search_products(page, query='chocolate')",
            "terminate_with_result": "",
            "step_by_step_reasoning": "Search",
            "result": {
                "output": output,
                "exception": exception,
                "stdout": "",
                "warnings": [],
                "recovery_results": [],
            },
        }

    def test_none_return_with_page_progress_resets_memory_and_loop_guard(self):
        wm = TaskWorkingMemory(known_skill_names={"prim_search_products"})
        guard = LoopGuard(semantic_abort_after=3)
        guard.reset_initial_state("/", "Home")
        failed = wm.observe_action(
            step=0,
            action=self.action({"outcome": "failure"}),
            relative_url="/search?q=bad",
        )
        guard.observe_step(
            0,
            "failed_search()",
            "/search?q=bad",
            "No results",
            semantic_failure_signature=failed.semantic_failure_signature,
        )
        self.assertEqual(wm.consecutive_semantic_failures, 1)
        self.assertEqual(guard.semantic_failure_streak, 1)

        for step, url, ax in (
            (1, "/search?q=chocolate", "Search results"),
            (2, "/item/B1", "Product details"),
        ):
            action = self.action()
            if step == 2:
                action["python_code"] = (
                    "async def act(page):\n    await page.get_by_role('link', name='B1').click()"
                )
            update = wm.observe_action(step=step, action=action, relative_url=url)
            decision = guard.observe_step(
                step,
                action["python_code"],
                url,
                ax,
                semantic_failure_signature=update.semantic_failure_signature,
            )
            self.assertEqual(
                update.receipt_class, "invalid"
            )  # Keep diagnostics; an empty return is not failure evidence.
            self.assertFalse(update.is_semantic_failure)
            self.assertIsNone(update.semantic_failure_signature)
            self.assertEqual(wm.consecutive_semantic_failures, 0)
            self.assertEqual(decision.semantic_failure_streak, 0)
            self.assertEqual(decision.status, "ok")
        self.assertEqual(wm.skill_fail_streaks["prim_search_products"], 0)
        self.assertEqual(wm.active_cooldown_skills(), {})

    def test_none_return_does_not_hide_exceptions_or_tool_validation_errors(self):
        for kind in ("exception", "validation_error", "failure", "incomplete"):
            with self.subTest(kind=kind):
                wm = TaskWorkingMemory(known_skill_names={"prim_search_products"})
                action = self.action()
                if kind == "exception":
                    action["result"]["exception"] = {
                        "type": "TimeoutError",
                        "args": ["selector timeout"],
                    }
                elif kind == "validation_error":
                    action["tool_calls"] = [
                        {"id": "bad", "name": "prim_search_products", "arguments": {}}
                    ]
                    action["tool_results"] = [
                        {
                            "name": "prim_search_products",
                            "receipt_class": "invalid",
                            "validation_error": "Missing query",
                            "execution_result": action["result"],
                        }
                    ]
                else:
                    action["result"]["output"] = {"outcome": kind}
                update = wm.observe_action(
                    step=0, action=action, relative_url="/item/new"
                )
                self.assertTrue(update.is_semantic_failure)
                self.assertEqual(wm.consecutive_semantic_failures, 1)

    def test_unchanged_page_still_triggers_no_progress_guard_for_none_returns(self):
        wm = TaskWorkingMemory()
        guard = LoopGuard(warn_after=2, abort_after=3)
        guard.reset_initial_state("/item/B1", "Same page")
        for step in range(3):
            action = self.action()
            action["python_code"] = (
                f"async def act(page):\n    await page.wait_for_timeout({step + 1})"
            )
            update = wm.observe_action(
                step=step, action=action, relative_url="/item/B1"
            )
            decision = guard.observe_step(
                step,
                action["python_code"],
                "/item/B1",
                "Same page",
                semantic_failure_signature=update.semantic_failure_signature,
            )
        self.assertEqual(decision.status, "abort")
        self.assertEqual(decision.no_progress_streak, 3)
        self.assertIn("no_progress_streak=3", decision.abort_reason)

    async def test_attempt_task_registers_unretrieved_and_hidden_primitives(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from skillweaver.attempt_task import attempt_task

        kb = KnowledgeBase(code="""async def inspect_matching_items(page):
    return None

async def prim_search_products(page, query: str):
    return None
""")
        kb.hide_unverified = True
        all_functions = kb.get_functions(force_return_all=True)
        visible = [f for f in all_functions if f["name"] == "inspect_matching_items"]
        action = self.action({"status": "no_match"})
        states = []
        for path in ("/", "/search?q=chocolate"):
            state = _DummyState(url="http://example.test" + path)
            state.relative_url = path
            state.save = lambda *args: None
            states.append(state)
        browser = SimpleNamespace(
            observe=AsyncMock(side_effect=states),
            active_page=SimpleNamespace(wait_for_load_state=AsyncMock()),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "skillweaver.attempt_task.create_skill_library_prompt",
            new=AsyncMock(return_value=(visible, "", "test")),
        ), patch(
            "skillweaver.attempt_task.codegen_generate",
            new=AsyncMock(return_value=action),
        ), patch(
            "skillweaver.attempt_task.codegen_do",
            new=AsyncMock(return_value=action["result"]),
        ), patch(
            "skillweaver.attempt_task.codegen_trajectory_to_string",
            return_value="test trajectory",
        ):
            _, actions = await attempt_task(
                browser,
                None,
                {"type": "prod", "task": "Search chocolate"},
                max_steps=1,
                knowledge_base=kb,
                store_dir=directory,
            )
        self.assertEqual(
            actions[0]["working_memory_snapshot"]["primary_skill"],
            "prim_search_products",
        )


if __name__ == "__main__":
    unittest.main()
