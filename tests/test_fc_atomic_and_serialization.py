"""Regressions for hidden atomic tools and uncopyable runtime return values."""

import contextvars
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from skillweaver.attempt_task import attempt_task
from skillweaver.evolution.utility import active_trace
from skillweaver.execution.fast_path import FastPathResult
from skillweaver.execution.tool_dispatcher import ToolDispatcher, ToolDispatchResult
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

PRIMITIVES = {
    "prim_search_products",
    "prim_open_search_result",
    "prim_press_option",
    "prim_click_buy_now",
    "prim_read_item_page",
    "prim_check_item_match",
    "prim_read_item_tab_text",
}


def make_kb():
    code = "\n\n".join(
        f'async def {name}(page):\n    """Browser operation.\n\n    Layer: {"atomic" if name.startswith("prim_") else "composite"}\n    """\n    return {{"outcome": "success"}}'
        for name in sorted(
            PRIMITIVES | {"prim_draft", "inspect_matching_items", "unrelated_workflow"}
        )
    )
    kb = KnowledgeBase(code=code)
    for fn in kb.get_functions(force_return_all=True):
        kb.metadata["functions"][fn["name"]] = {
            "test_count": int(fn["name"] != "prim_draft"),
            "version": 1,
            "events": [],
        }
    return kb


def tool_call(name, arguments):
    return {
        "id": "call_test",
        "name": name,
        "arguments": arguments,
        "raw_arguments": json.dumps(arguments),
    }


def execution(output=None):
    return {
        "output": {"outcome": "success"} if output is None else output,
        "exception": None,
        "stdout": "",
        "warnings": [],
        "recovery_results": [],
    }


class AtomicExposureTests(unittest.IsolatedAsyncioTestCase):
    async def run_task(
        self,
        call,
        routing=None,
        visible_names=("inspect_matching_items",),
        mode="function_calling",
        execution_output=None,
    ):
        kb = make_kb()
        functions = kb.get_functions(force_return_all=True)
        visible = [
            next(f for f in functions if f["name"] == name) for name in visible_names
        ]
        page = SimpleNamespace(
            url="http://example.test/item", wait_for_load_state=AsyncMock()
        )
        state = SimpleNamespace(
            url=page.url,
            relative_url="/item",
            title="Item",
            screenshot=None,
            get_axtree_string=lambda: "Item options and Buy Now",
            save=lambda *args: None,
        )
        browser = SimpleNamespace(
            active_page=page, observe=AsyncMock(return_value=state)
        )
        lm = AsyncMock(return_value={"content": "", "tool_calls": [call]})
        lm.image_url_content_piece = lambda image: {"type": "text", "text": "image"}
        trace = Mock()
        token = active_trace.set(trace)
        try:
            with tempfile.TemporaryDirectory() as directory, patch(
                "skillweaver.attempt_task.create_skill_library_prompt",
                new=AsyncMock(
                    return_value=(visible, "reference cards", "test retrieval")
                ),
            ), patch(
                "skillweaver.agent.codegen_do",
                new=AsyncMock(return_value=execution(execution_output)),
            ) as execute, patch(
                "skillweaver.sanity_check_code.sanity_check_codegen_code",
                return_value=[],
            ), patch(
                "skillweaver.attempt_task.codegen_generate",
                new=AsyncMock(
                    return_value={
                        "python_code": "",
                        "terminate_with_result": "finished",
                        "step_by_step_reasoning": "",
                    }
                ),
            ), patch(
                "skillweaver.attempt_task.codegen_trajectory_to_string",
                return_value="trajectory",
            ):
                _, actions = await attempt_task(
                    browser,
                    lm,
                    {"type": "prod", "task": "Select options and buy"},
                    max_steps=1,
                    knowledge_base=kb,
                    store_dir=directory,
                    execution_mode=mode,
                    retrieval_layer_routing=routing,
                )
                prediction = json.loads(
                    (Path(directory) / "relevant_function_prediction.json").read_text()
                )
                return actions[0], lm, execute.await_count, prediction, trace
        finally:
            active_trace.reset(token)

    async def test_default_and_explicit_two_tier_expose_all_verified_atomics(self):
        for routing in (None, "two_tier"):
            with self.subTest(routing=routing):
                action, lm, count, prediction, trace = await self.run_task(
                    tool_call("prim_search_products", {}), routing
                )
                self.assertEqual(count, 1)
                self.assertFalse(action["tool_results"][0]["validation_error"])
                tools = {
                    t["function"]["name"]: t["function"]
                    for t in lm.await_args.kwargs["tools"]
                }
                self.assertTrue(PRIMITIVES <= tools.keys())
                self.assertNotIn("prim_draft", tools)
                self.assertNotIn("unrelated_workflow", tools)
                allowed = tools["run_skill_sequence"]["parameters"]["properties"][
                    "steps"
                ]["items"]["properties"]["skill_name"]["enum"]
                self.assertEqual(set(allowed), PRIMITIVES | {"inspect_matching_items"})
                self.assertEqual(
                    [f["name"] for f in prediction["functions"]],
                    ["inspect_matching_items"],
                )
                exposed = {
                    f["name"] for c in trace.expose.call_args_list for f in c.args[0]
                }
                self.assertTrue(PRIMITIVES <= exposed)

    async def test_two_tier_sequence_executes_atomic_steps(self):
        steps = [
            {"skill_name": name, "arguments": {}}
            for name in ("prim_press_option", "prim_press_option", "prim_click_buy_now")
        ]
        action, _, count, _, _ = await self.run_task(
            tool_call("run_skill_sequence", {"steps": steps}), "two_tier"
        )
        self.assertEqual(count, 3)
        self.assertEqual(action["result"]["output"]["executed_steps"], 3)
        self.assertFalse(action["tool_results"][0]["validation_error"])

    async def test_two_tier_fallback_may_call_verified_atomic(self):
        action, _, count, _, _ = await self.run_task(
            tool_call(
                "execute_playwright_code",
                {
                    "python_code": "async def act(page):\n    return await prim_click_buy_now(page)",
                    "reasoning": "Buy configured item",
                },
            ),
            "two_tier",
        )
        self.assertEqual(count, 1)
        self.assertFalse(action["tool_results"][0]["validation_error"])

    async def test_flat_and_codegen_keep_existing_retrieval_scope(self):
        action, lm, count, _, _ = await self.run_task(
            tool_call("prim_click_buy_now", {}), "flat"
        )
        self.assertEqual(count, 0)
        self.assertTrue(action["tool_results"][0]["validation_error"])
        self.assertNotIn(
            "prim_click_buy_now",
            [t["function"]["name"] for t in lm.await_args.kwargs["tools"]],
        )
        _, lm, count, _, _ = await self.run_task(
            tool_call("prim_click_buy_now", {}), "two_tier", mode="codegen"
        )
        lm.assert_not_awaited()
        self.assertEqual(count, 0)

    async def test_already_visible_atomics_are_not_duplicated(self):
        _, lm, _, _, _ = await self.run_task(
            tool_call("prim_search_products", {}),
            "two_tier",
            visible_names=("inspect_matching_items", "prim_search_products"),
        )
        names = [t["function"]["name"] for t in lm.await_args.kwargs["tools"]]
        self.assertEqual(len(names), len(set(names)))

    async def test_runtime_context_survives_dispatch_and_action_logging(self):
        context = contextvars.copy_context()
        action, _, count, _, _ = await self.run_task(
            tool_call("prim_search_products", {}),
            "two_tier",
            execution_output={"status": "success", "runtime_context": context},
        )
        self.assertEqual(count, 1)
        json.dumps(action, allow_nan=False)
        self.assertEqual(action["result"]["output"]["status"], "success")
        self.assertIsInstance(action["result"]["output"]["runtime_context"], str)

    async def test_atomic_tools_still_obey_disabled_and_cooldown_checks(self):
        kb = make_kb()
        with tempfile.TemporaryDirectory() as directory:
            dispatcher = ToolDispatcher(
                browser=None,
                knowledge_base=kb,
                visible_functions=kb.get_functions(),
                disabled_function_names=["prim_click_buy_now"],
                store_dir=directory,
                cooldown_skills={"prim_search_products": "Skill is on cooldown"},
            )
            self.assertNotIn(
                "prim_click_buy_now",
                [t["function"]["name"] for t in dispatcher.tools()],
            )
            for name in ("prim_click_buy_now", "prim_search_products", "prim_draft"):
                result = await dispatcher.dispatch(tool_call(name, {}))
                self.assertTrue(result.validation_error)


class SafeDispatchSerializationTests(unittest.TestCase):
    def test_context_payload_is_json_safe_without_mutating_original(self):
        ctx = contextvars.copy_context()
        raw = {"output": {"status": "success", "page_context": ctx}, "exception": None}
        result = ToolDispatchResult(
            "original_id",
            "execute_playwright_code",
            {"python_code": "..."},
            execution_result=raw,
            receipt_class="success",
        )
        payload = result.to_dict()
        json.dumps(payload, allow_nan=False)
        self.assertEqual(payload["tool_call_id"], "original_id")
        self.assertEqual(payload["execution_result"]["output"]["status"], "success")
        self.assertIsInstance(
            payload["execution_result"]["output"]["page_context"], str
        )
        self.assertIs(raw["output"]["page_context"], ctx)

    def test_cycles_and_unrepresentable_runtime_objects_do_not_crash(self):
        class RuntimeObject:
            def __deepcopy__(self, memo):
                raise AssertionError("Runtime objects must not be deep-copied")

            def __repr__(self):
                raise RuntimeError("Object is closed")

        cycle = []
        cycle.append(cycle)
        raw = {
            "output": {
                "runtime": RuntimeObject(),
                "cycle": cycle,
                "items": {1, 2},
                "not_finite": float("nan"),
            },
            "exception": {"type": "Example", "args": ("message",)},
        }
        payload = ToolDispatchResult(
            "id", "example", {}, execution_result=raw
        ).to_dict()
        json.dumps(payload, allow_nan=False)
        self.assertEqual(payload["execution_result"]["exception"]["args"], ["message"])
        self.assertIn(
            "circular", str(payload["execution_result"]["output"]["cycle"]).lower()
        )
        self.assertEqual(set(payload["execution_result"]["output"]["items"]), {1, 2})

    def test_fastpath_uses_the_same_safe_serialization_boundary(self):
        result = FastPathResult(
            execution_result={"output": contextvars.copy_context(), "exception": None}
        )
        json.dumps(result.to_dict(), allow_nan=False)
