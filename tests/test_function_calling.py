"""Function calling protocol, dispatcher boundaries and sequential side effects."""

import ast
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import openai

from skillweaver.agent import build_tool_calling_messages, tool_calling_generate
from skillweaver.execution.fast_path import FastPathExecutor
from skillweaver.execution.tool_dispatcher import ToolDispatcher, error_outcome
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.lm import completion_openai

SOURCE = '''async def prim_select(page, label: str, axis: str = ""):
    """Select a visible option.

    Capability: stage

    Args:
        label: Exact visible option label.
        axis: The visible option axis.

    Returns:
        A selection receipt.
    """
    return {"status": "selected", "label": label}

async def prim_buy(page):
    """Buy the configured item. Capability: commit"""
    return {"status": "purchased"}

async def draft_skill(page):
    """An unverified skill."""
    return {"outcome": "success"}
'''


def kb_and_functions():
    kb = KnowledgeBase(code=SOURCE)
    for name in ("prim_select", "prim_buy", "draft_skill"):
        kb.metadata["functions"][name] = {
            "test_count": int(name != "draft_skill"),
            "version": 1,
            "events": [],
        }
    return kb, kb.get_functions(force_return_all=True)


def outcome(status="selected", exception=None):
    return {
        "output": {"status": status},
        "exception": exception,
        "stdout": "",
        "warnings": [],
        "recovery_results": [],
    }


def call(name, args, id="call_1"):
    return {
        "id": id,
        "name": name,
        "arguments": args,
        "raw_arguments": json.dumps(args),
    }


def client_response(calls=None):
    response = SimpleNamespace(
        usage=SimpleNamespace(completion_tokens=1, prompt_tokens=2),
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="reason", tool_calls=calls))
        ],
    )
    create = AsyncMock(return_value=response)
    return (
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
        create,
    )


class TestToolProvider(unittest.IsolatedAsyncioTestCase):
    async def test_raw_calls_and_malformed_arguments_preserve_ids(self):
        calls = [
            SimpleNamespace(
                id="a",
                function=SimpleNamespace(name="prim_select", arguments='{"label":"L"}'),
            ),
            SimpleNamespace(
                id="b", function=SimpleNamespace(name="prim_buy", arguments="bad")
            ),
        ]
        client, create = client_response(calls)
        kb, fns = kb_and_functions()
        result = await completion_openai(
            client,
            "gpt-4o",
            [],
            tools=kb.get_openai_tools(fns),
            return_tool_calls_raw=True,
        )
        self.assertEqual([c["id"] for c in result["tool_calls"]], ["a", "b"])
        self.assertIsNone(result["tool_calls"][1]["arguments"])
        self.assertNotIn("response_format", create.await_args.kwargs)
        self.assertFalse(create.await_args.kwargs["parallel_tool_calls"])

    async def test_required_text_retries_and_never_executes_text(self):
        client, create = client_response()
        with patch("skillweaver.lm.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(ValueError):
                await completion_openai(
                    client,
                    "gpt-4o",
                    [],
                    tools=[{"type": "function", "function": {"name": "a"}}],
                    return_tool_calls_raw=True,
                )
        self.assertEqual(create.await_count, 5)

    async def test_provider_fallback_does_not_mutate_tool_definitions(self):
        client, create = client_response(
            [
                SimpleNamespace(
                    id="a", function=SimpleNamespace(name="a", arguments="{}")
                )
            ]
        )
        ok = create.return_value

        def bad(message):
            return openai.BadRequestError(
                message,
                response=httpx.Response(
                    400, request=httpx.Request("POST", "https://example.test")
                ),
                body=None,
            )

        create.side_effect = [
            bad("parallel_tool_calls not supported"),
            bad("strict not supported"),
            ok,
        ]
        tools = [{"type": "function", "function": {"name": "a", "strict": False}}]
        await completion_openai(
            client, "gpt-4o", [], tools=tools, return_tool_calls_raw=True
        )
        self.assertNotIn("parallel_tool_calls", create.await_args.kwargs)
        self.assertNotIn("strict", create.await_args.kwargs["tools"][0]["function"])
        self.assertIn("strict", tools[0]["function"])


class TestToolDispatcher(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.kb, self.fns = kb_and_functions()
        self.disabled = []
        self.browser = SimpleNamespace(
            active_page=SimpleNamespace(url="http://example.test/item")
        )
        self.dispatcher = ToolDispatcher(
            browser=self.browser,
            knowledge_base=self.kb,
            visible_functions=self.fns,
            disabled_function_names=self.disabled,
            store_dir=self.temp.name,
        )

    def test_schema_required_defaults_and_verified_whitelist(self):
        tools = self.dispatcher.tools()
        names = [t["function"]["name"] for t in tools]
        self.assertNotIn("draft_skill", names)
        skill = next(
            t["function"] for t in tools if t["function"]["name"] == "prim_select"
        )
        self.assertEqual(skill["parameters"]["required"], ["label"])
        self.assertFalse(skill["parameters"]["additionalProperties"])
        self.assertIn(
            "visible option", skill["parameters"]["properties"]["label"]["description"]
        )
        self.assertFalse(skill["strict"])

    async def test_schema_rejection_and_disabled_do_not_execute(self):
        with patch.object(self.dispatcher, "execute", new=AsyncMock()) as execute:
            for name, args in [
                ("draft_skill", {}),
                ("unknown", {}),
                ("prim_select", {}),
                ("prim_select", {"label": "L", "extra": 1}),
                ("prim_select", []),
            ]:
                self.assertTrue(
                    (await self.dispatcher.dispatch(call(name, args))).validation_error
                )
            self.disabled.append("prim_buy")
            self.assertTrue(
                (await self.dispatcher.dispatch(call("prim_buy", {}))).validation_error
            )
            execute.assert_not_awaited()

    async def test_batch_validates_entire_sequence_before_side_effects(self):
        with patch.object(self.dispatcher, "execute", new=AsyncMock()) as execute:
            result = await self.dispatcher.dispatch(
                call(
                    "run_skill_sequence",
                    {
                        "steps": [
                            {"skill_name": "prim_select", "arguments": {"label": "L"}},
                            {
                                "skill_name": "prim_buy",
                                "arguments": {"unexpected": True},
                            },
                        ]
                    },
                )
            )
            self.assertTrue(result.validation_error)
            execute.assert_not_awaited()

    async def test_size_color_buy_is_one_round_sequential_and_stops_on_failure(self):
        steps = [
            {"skill_name": "prim_select", "arguments": {"label": "L", "axis": "Size"}},
            {
                "skill_name": "prim_select",
                "arguments": {"label": "Blue", "axis": "Color"},
            },
            {"skill_name": "prim_buy", "arguments": {}},
        ]
        with patch.object(
            self.dispatcher,
            "execute",
            new=AsyncMock(side_effect=[outcome(), outcome(), outcome("purchased")]),
        ) as execute:
            result = await self.dispatcher.dispatch(
                call("run_skill_sequence", {"steps": steps})
            )
            self.assertEqual(execute.await_count, 3)
            self.assertEqual(result.execution_result["output"]["executed_steps"], 3)
            tree = ast.parse(result.equivalent_python_code)
            self.assertEqual(
                len(tree.body), 1
            )  # One equivalent act, not overwritten definitions.
            self.assertIn("Blue", execute.await_args_list[1].args[0])
        with patch.object(
            self.dispatcher,
            "execute",
            new=AsyncMock(side_effect=[outcome(), outcome("not_offered")]),
        ) as execute:
            result = await self.dispatcher.dispatch(
                call("run_skill_sequence", {"steps": steps})
            )
            self.assertEqual(execute.await_count, 2)
            self.assertEqual(result.execution_result["output"]["executed_steps"], 2)
            self.assertNotEqual(result.receipt_class, "success")

    async def test_batch_terminal_and_hotfix_disable_preserve_completed_prefix(self):
        steps = [
            {"skill_name": "prim_select", "arguments": {"label": "L"}},
            {"skill_name": "prim_buy", "arguments": {}},
        ]

        async def disable_after_first(code):
            self.disabled.append("prim_buy")
            return outcome()

        with patch.object(
            self.dispatcher, "execute", side_effect=disable_after_first
        ) as execute:
            result = await self.dispatcher.dispatch(
                call("run_skill_sequence", {"steps": steps})
            )
            self.assertEqual(execute.await_count, 1)
            self.assertEqual(result.execution_result["output"]["executed_steps"], 1)
            self.assertTrue(result.validation_error)
        self.disabled.clear()
        self.dispatcher.terminal_url_patterns = ["/done"]

        async def finish(code):
            self.browser.active_page.url = "http://example.test/done"
            return outcome()

        with patch.object(self.dispatcher, "execute", side_effect=finish) as execute:
            result = await self.dispatcher.dispatch(
                call("run_skill_sequence", {"steps": steps})
            )
            self.assertEqual(execute.await_count, 1)
            self.assertEqual(
                result.execution_result["output"]["stopped_reason"], "terminal_url"
            )

    async def test_fallback_rejected_code_returns_validation_receipt(self):
        with patch(
            "skillweaver.sanity_check_code.sanity_check_codegen_code",
            return_value=["bad selector"],
        ), patch.object(self.dispatcher, "execute", new=AsyncMock()) as execute:
            result = await self.dispatcher.dispatch(
                call(
                    "execute_playwright_code",
                    {"python_code": "await page.click('x')", "reasoning": "click"},
                )
            )
            self.assertIn("bad selector", result.validation_error)
            execute.assert_not_awaited()

    async def test_trusted_wrapper_still_uses_codegen_safety_and_telemetry(self):
        # Exercise real dynamic module execution, rather than replacing dispatcher.execute.
        result = await self.dispatcher.dispatch(call("prim_select", {"label": "L"}))
        self.assertFalse(result.validation_error)
        self.assertIsNone(result.execution_result["exception"])
        self.assertEqual(result.execution_result["output"]["label"], "L")
        self.dispatcher.safety_policy = "strict"
        result = await self.dispatcher.dispatch(call("prim_buy", {}))
        self.assertEqual(
            result.execution_result["exception"]["type"], "SafetyPolicyBlocked"
        )

    async def test_large_results_and_recovery_hooks(self):
        healer = SimpleNamespace(apply_recoveries=lambda *args, **kw: [])
        self.dispatcher.self_healer = healer
        large = outcome()
        large["output"] = {"outcome": "success", "data": "x" * 50000}
        with patch("skillweaver.agent.codegen_do", new=AsyncMock(return_value=large)):
            result = await self.dispatcher.dispatch(call("prim_buy", {}))
        self.assertFalse(result.validation_error)
        self.assertTrue(os.path.isfile(result.execution_result["offload_path"]))


class TestToolHistory(unittest.IsolatedAsyncioTestCase):
    async def test_frozen_prefix_and_matching_all_ids(self):
        state = SimpleNamespace(
            url="http://example.test",
            title="Item",
            screenshot=None,
            get_axtree_string=lambda: "Size L, Color Blue, Buy Now",
        )
        lm = SimpleNamespace(
            image_url_content_piece=lambda image: {"type": "text", "text": "screenshot"}
        )
        before = build_tool_calling_messages(lm, [state], [], "buy")
        action = {
            "tool_calls": [
                call("prim_select", {"label": "L"}, "a"),
                call("prim_buy", {}, "b"),
            ],
            "tool_results": [{"ok": True}, {"ok": False}],
            "result": outcome(),
            "python_code": "",
            "terminate_with_result": "",
        }
        after = build_tool_calling_messages(lm, [state, state], [action], "buy")
        self.assertEqual(before[:2], after[:2])
        self.assertEqual(
            [m["tool_call_id"] for m in after if m["role"] == "tool"], ["a", "b"]
        )
        self.assertNotIn("async def", before[1]["content"])

    async def test_parallel_calls_rejected_without_any_dispatch(self):
        state = SimpleNamespace(
            url="http://example.test",
            title="Item",
            screenshot=None,
            get_axtree_string=lambda: "",
        )
        lm = AsyncMock(
            return_value={
                "content": "",
                "tool_calls": [call("prim_buy", {}, "a"), call("prim_buy", {}, "b")],
            }
        )
        lm.image_url_content_piece = lambda image: {"type": "text", "text": "image"}
        dispatcher = SimpleNamespace(
            disabled=[], tools=lambda: [], dispatch=AsyncMock()
        )
        action = await tool_calling_generate(lm, [state], [], "buy", dispatcher)
        dispatcher.dispatch.assert_not_awaited()
        self.assertEqual(len(action["tool_results"]), 2)
        self.assertTrue(action["result"]["exception"])

    async def test_fastpath_real_tools_and_defer(self):
        kb, fns = kb_and_functions()
        fn = next(f for f in fns if f["name"] == "prim_select")
        executor = FastPathExecutor()
        lm = AsyncMock(
            return_value={
                "content": "",
                "tool_calls": [
                    call("defer_to_slow_path", {"reason": "need observation"})
                ],
            }
        )
        response = await executor.extract_args_text_only(
            lm, "select L", fn, {}, execution_mode="function_calling"
        )
        self.assertFalse(response["can_handle_in_one_call"])
        self.assertNotIn("json_schema", lm.await_args.kwargs)
        self.assertEqual(
            [t["function"]["name"] for t in lm.await_args.kwargs["tools"]],
            ["prim_select", "defer_to_slow_path"],
        )


class TestFunctionCallingIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_attempt_task_batches_once_without_duplicate_execution(self):
        from skillweaver.attempt_task import attempt_task

        kb, fns = kb_and_functions()
        page = SimpleNamespace(
            url="http://example.test/item", wait_for_load_state=AsyncMock()
        )

        def state():
            return SimpleNamespace(
                url=page.url,
                relative_url=page.url.replace("http://example.test", ""),
                title="Item",
                screenshot=None,
                get_axtree_string=lambda: "Size L Color Blue Buy Now",
                save=lambda *args: None,
            )

        browser = SimpleNamespace(
            active_page=page, observe=AsyncMock(side_effect=state)
        )
        lm = AsyncMock(
            return_value={
                "content": "Use observed controls",
                "tool_calls": [
                    call(
                        "run_skill_sequence",
                        {
                            "steps": [
                                {
                                    "skill_name": "prim_select",
                                    "arguments": {"label": "L", "axis": "Size"},
                                },
                                {
                                    "skill_name": "prim_select",
                                    "arguments": {"label": "Blue", "axis": "Color"},
                                },
                                {"skill_name": "prim_buy", "arguments": {}},
                            ]
                        },
                    )
                ],
            }
        )
        lm.image_url_content_piece = lambda image: {"type": "text", "text": "image"}

        async def execute(**kwargs):
            if "prim_buy" in kwargs["code"]:
                page.url = "http://example.test/done"
                return outcome("purchased")
            return outcome()

        with tempfile.TemporaryDirectory() as directory, patch(
            "skillweaver.attempt_task.create_skill_library_prompt",
            new=AsyncMock(return_value=(fns, "", "test")),
        ), patch(
            "skillweaver.agent.codegen_do", new=AsyncMock(side_effect=execute)
        ) as do, patch(
            "skillweaver.attempt_task.codegen_do", new=AsyncMock()
        ) as legacy_do:
            states, actions = await attempt_task(
                browser,
                lm,
                {"type": "prod", "task": "Select L and Blue and buy"},
                max_steps=4,
                knowledge_base=kb,
                store_dir=directory,
                execution_mode="function_calling",
                terminal_url_patterns=["/done"],
            )
            self.assertEqual(len(actions), 1)
            self.assertEqual(len(states), 2)
            self.assertEqual(do.await_count, 3)
            self.assertEqual(lm.await_count, 1)
            legacy_do.assert_not_awaited()
            with open(os.path.join(directory, "000_action.json")) as stream:
                saved = json.load(stream)
            self.assertEqual(saved["tool_call"]["name"], "run_skill_sequence")
            self.assertEqual(saved["result"]["output"]["executed_steps"], 3)

    async def test_fastpath_dispatches_original_call_and_preserves_id(self):
        kb, fns = kb_and_functions()
        fn = next(f for f in fns if f["name"] == "prim_select")
        lm = AsyncMock(
            return_value={
                "content": "",
                "tool_calls": [call("prim_select", {"label": "L"}, "fast_id")],
            }
        )
        executor = FastPathExecutor()
        with tempfile.TemporaryDirectory() as directory, patch(
            "skillweaver.agent.codegen_do", new=AsyncMock(return_value=outcome())
        ) as execute:
            result = await executor.try_execute(
                browser=SimpleNamespace(
                    active_page=SimpleNamespace(url="http://example.test/item")
                ),
                lm=lm,
                task_string="Select the size L option",
                knowledge_base=kb,
                visible_functions=[fn],
                retrieval_trace=None,
                store_dir=directory,
                execution_mode="function_calling",
            )
        self.assertTrue(result.succeeded, result.fallback_reason)
        self.assertEqual(execute.await_count, 1)
        self.assertEqual(result.tool_calls[0]["id"], "fast_id")
        self.assertEqual(result.tool_results[0]["tool_call_id"], "fast_id")

    async def test_fastpath_capability_veto_precedes_llm(self):
        kb, fns = kb_and_functions()
        fn = next(f for f in fns if f["name"] == "prim_select")
        lm = AsyncMock()
        with tempfile.TemporaryDirectory() as directory:
            result = await FastPathExecutor().try_execute(
                browser=None,
                lm=lm,
                task_string="Buy the item",
                knowledge_base=kb,
                visible_functions=[fn],
                retrieval_trace=None,
                store_dir=directory,
                execution_mode="function_calling",
                terminal_url_patterns=["/done"],
            )
        lm.assert_not_awaited()
        self.assertIn("CapabilityVeto", result.fallback_reason)


class TestToolRegressionBoundaries(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_failure_keeps_the_original_browser_receipt(self):
        kb, fns = kb_and_functions()
        from unittest.mock import Mock

        healer = Mock()
        healer.apply_recoveries.side_effect = RuntimeError("healer unavailable")
        original = outcome("purchased")
        original["recovery_results"] = [{"locator": "fixed"}]
        with tempfile.TemporaryDirectory() as directory:
            dispatcher = ToolDispatcher(
                browser=None,
                knowledge_base=kb,
                visible_functions=fns,
                disabled_function_names=[],
                store_dir=directory,
                self_healer=healer,
            )
            with patch(
                "skillweaver.agent.codegen_do", new=AsyncMock(return_value=original)
            ):
                dispatched = await dispatcher.dispatch(call("prim_buy", {}))
        self.assertFalse(dispatched.validation_error)
        self.assertEqual(dispatched.execution_result["output"]["status"], "purchased")
        self.assertIn("Self-healer failed", dispatched.execution_result["warnings"][0])
        healer.apply_recoveries.assert_called_once()

    def test_unsafe_boolean_and_fractional_integer_are_rejected(self):
        from skillweaver.knowledge_base.generate_schema import (
            coerce_arguments_to_function_ast,
        )
        from skillweaver.execution.schema_guard import validate_skill_arguments

        source = "async def adjust(page, quantity: int, buy: bool = False):\n    pass"
        node = ast.parse(source).body[0]
        values = coerce_arguments_to_function_ast(
            node, {"quantity": "1.5", "buy": "maybe"}
        )
        self.assertFalse(validate_skill_arguments(source, values).valid)

    def test_unverified_atomic_receipts_cannot_continue_to_buy(self):
        from skillweaver.execution.receipt import classify_receipt

        for receipt in (
            {"status": "selected", "pressed": False},
            {"status": "selection_unverified"},
            {"status": "not_offered"},
            {"status": "purchase_unverified"},
        ):
            self.assertNotEqual(classify_receipt(receipt)[0], "success")

    async def test_sync_and_positional_only_skill_wrappers(self):
        code = '''def prim_read_sync(page, label: str, /, count: int = 1):
    """Read a label."""
    return {"outcome": "success", "label": label, "count": count}
'''
        kb = KnowledgeBase(code=code)
        kb.metadata["functions"]["prim_read_sync"] = {"test_count": 1}
        with tempfile.TemporaryDirectory() as directory:
            dispatcher = ToolDispatcher(
                browser=SimpleNamespace(active_page=None),
                knowledge_base=kb,
                visible_functions=kb.get_functions(),
                disabled_function_names=[],
                store_dir=directory,
            )
            result = await dispatcher.dispatch(
                call("prim_read_sync", {"label": "visible", "count": "2"})
            )
        self.assertFalse(result.validation_error)
        self.assertIsNone(result.execution_result["exception"])
        self.assertEqual(result.execution_result["output"]["count"], 2)

    def test_large_tool_observation_keeps_validation_error_and_matching_id(self):
        state = SimpleNamespace(
            url="http://example.test",
            title="Item",
            screenshot=None,
            get_axtree_string=lambda: "",
        )
        lm = SimpleNamespace(
            image_url_content_piece=lambda image: {"type": "text", "text": "image"}
        )
        large = outcome()
        large["output"] = {"data": "x" * 50000}
        action = {
            "python_code": "# rejected",
            "terminate_with_result": "",
            "result": large,
            "tool_calls": [call("prim_select", {}, "large_id")],
            "tool_results": [
                {
                    "receipt_class": "invalid",
                    "validation_error": "required label missing",
                    "execution_result": large,
                }
            ],
        }
        messages = build_tool_calling_messages(lm, [state, state], [action], "select")
        tool = next(m for m in messages if m["role"] == "tool")
        self.assertEqual(tool["tool_call_id"], "large_id")
        self.assertIn("required label missing", tool["content"])
        self.assertLess(len(tool["content"]), 13000)
