"""Phase 3B + Phase 3A 修复项单元测试与集成测试：
1. AST 定点热修器（单行/多行/变量赋值定位器替换 + 防过拟合参数丢失拦截）；
2. ProductionSelfHealer 闭环（热修 -> 三态版本库晋升 v1->v2 -> 内存 KB 热更新 -> 解除禁用 -> 可一键回滚）；
3. mock_ops_admin 全站 UI v1 <-> UI v2 改版差异（Orders / Products / Tickets / Global Search）；
4. ReplayGate 参数生成接地（SiteProbe 枚举 + 成功轨迹注入）；
5. Dashboard AST 自修复统计 + Eval 3A/3B/3C 自愈日志加载。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from skillweaver.evolution.self_healer import (
    ProductionSelfHealer,
    patch_locator_in_function_ast,
)
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase


class TestASTLocatorHotfixer(unittest.TestCase):
    def test_patch_inline_single_line_click(self):
        src = '''async def ship_order(page, order_code: str, tracking_no: str):
    """Ship an order and return receipt."""
    await page.goto("/orders")
    row = page.get_by_role("row").filter(has_text=order_code).first
    await row.get_by_role("link", name="Edit").click()
    await page.get_by_role("combobox", name="Order Status").select_option("shipped")
    await page.get_by_role("textbox", name="Tracking Number").fill(tracking_no)
    await page.get_by_role("button", name="Update Order").click()
    return {"order_code": order_code, "tracking_no": tracking_no}
'''
        lines = src.splitlines()
        offset = next(i for i, l in enumerate(lines) if "Update Order" in l)
        patched, msg = patch_locator_in_function_ast(
            src,
            offset_line=offset,
            action_name="click",
            new_locator_code='page.get_by_role("button", name="Save Order Changes")',
        )
        self.assertIsNotNone(patched, msg)
        self.assertIn("Save Order Changes", patched)
        self.assertNotIn("Update Order", patched)
        self.assertIn("return {", patched)

    def test_patch_multiline_chained_call(self):
        src = '''async def create_item(page, sku: str, name: str):
    """Create catalog item."""
    await page.goto("/products")
    await page.get_by_placeholder("SKU-1011").fill(sku)
    await page.get_by_role("textbox", name="Product Name").fill(name)
    await page.get_by_role(
        "button",
        name="Create Product",
        exact=True,
    ).click()
    return {"sku": sku, "name": name}
'''
        lines = src.splitlines()
        # Python traceback points at the `.click()` closing line
        offset = next(i for i, l in enumerate(lines) if ").click()" in l)
        patched, msg = patch_locator_in_function_ast(
            src,
            offset_line=offset,
            action_name="click",
            new_locator_code='page.get_by_role("button", name="Add Catalog Item", exact=True)',
        )
        self.assertIsNotNone(patched, msg)
        self.assertIn("Add Catalog Item", patched)
        self.assertNotIn("Create Product", patched)

    def test_patch_locator_variable_assignment(self):
        src = '''async def update_ticket(page, ticket_code: str, note: str):
    """Update ticket note."""
    await page.goto("/tickets")
    await page.get_by_role("row").filter(has_text=ticket_code).get_by_role("link", name="Handle").click()
    await page.get_by_role("textbox", name="Resolution Note").fill(note)
    submit_btn = page.get_by_role("button", name="Update Ticket")
    await submit_btn.wait_for(state="visible")
    await submit_btn.click()
    return {"ticket_code": ticket_code, "note": note}
'''
        lines = src.splitlines()
        offset = next(i for i, l in enumerate(lines) if "submit_btn.click()" in l)
        patched, msg = patch_locator_in_function_ast(
            src,
            offset_line=offset,
            action_name="click",
            new_locator_code='page.get_by_role("button", name="Submit Ticket Update")',
        )
        self.assertIsNotNone(patched, msg)
        self.assertIn("Submit Ticket Update", patched)
        self.assertNotIn("Update Ticket", patched)

    def test_anti_overfitting_rejects_dropped_business_param(self):
        src = '''async def open_order(page, order_code: str):
    """Open order detail page."""
    await page.goto("/orders")
    await page.get_by_role("row").filter(has_text=order_code).get_by_role("link", name="Edit").click()
    return {"order_code": order_code}
'''
        lines = src.splitlines()
        offset = next(i for i, l in enumerate(lines) if "filter(has_text=order_code)" in l)
        # Simulated overfitted LLM locator hardcoding a specific order instead of `order_code`
        patched, msg = patch_locator_in_function_ast(
            src,
            offset_line=offset,
            action_name="click",
            new_locator_code='page.get_by_role("row", name="ORD-2026-001").get_by_role("link", name="Edit")',
        )
        self.assertIsNone(patched)
        self.assertIn("overfitted", msg.lower())
        self.assertIn("order_code", msg)


class TestProductionSelfHealer(unittest.TestCase):
    def test_end_to_end_hotfix_promotes_v2_and_supports_rollback(self):
        v1_code = '''async def ship_order(page, order_code: str, tracking_no: str):
    """Ship an order."""
    await page.goto("/orders")
    await page.get_by_role("row").filter(has_text=order_code).get_by_role("link", name="Edit").click()
    await page.get_by_role("combobox", name="Order Status").select_option("shipped")
    await page.get_by_role("textbox", name="Tracking Number").fill(tracking_no)
    await page.get_by_role("button", name="Update Order").click()
    return {"order_code": order_code, "tracking_no": tracking_no}
'''
        kb = KnowledgeBase()
        kb._apply(v1_code, "initial")
        kb.metadata["functions"]["ship_order"] = {
            "layer": "atomic", "dependencies": [],
            "version": 1,
            "test_count": 1,
            "references": ["iter_0"],
            "events": [{"type": "update", "reference": "iter_0"}],
        }

        with tempfile.TemporaryDirectory() as tmp:
            healer = ProductionSelfHealer(kb, store_dir=tmp)
            fn_src = kb.get_functions(force_return_all=True)[0]["source"]
            offset = next(i for i, l in enumerate(fn_src.splitlines()) if "Update Order" in l)
            disabled = ["ship_order"]

            fake_recovery = [
                {
                    "action_name": "click",
                    "outcome": "success",
                    "attempts": [
                        {
                            "choice": "D",
                            "locator_code": 'page.get_by_role("button", name="Save Order Changes")',
                            "error": "",
                        }
                    ],
                    "debug": {
                        "error_function_name": "ship_order",
                        "error_function_offset_line": offset,
                        "error_function_source": fn_src,
                    },
                }
            ]

            events = healer.apply_recoveries(
                fake_recovery, task_id="task_01", step=0, disabled_function_names=disabled
            )
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0].applied, events[0].reason)
            self.assertEqual(events[0].old_version, 1)
            self.assertEqual(events[0].new_version, 2)

            # In-memory KB immediately hot-swapped & re-enabled!
            self.assertIn("Save Order Changes", kb.code)
            self.assertNotIn("Update Order", kb.code)
            self.assertEqual(disabled, [])

            # Three-state store archived v1 -> deprecated, promoted v2 -> verified
            reloaded = VersionedSkillStore.load(tmp)
            self.assertEqual(reloaded.get_active_verified("ship_order").version, 2)
            self.assertEqual(reloaded.get_version("ship_order", 1).state, "deprecated")
            self.assertTrue((Path(tmp) / "hotfix_events.json").exists())

            # Rollback restores v1 cleanly
            restored = reloaded.rollback("ship_order", target_version=1, reason="revert_to_uiv1")
            self.assertEqual(restored.version, 1)
            self.assertIn("Update Order", reloaded.export_code(include_drafts=False))


class TestMockOpsAdminFullUIv2(unittest.TestCase):
    def test_all_four_workflows_change_between_v1_and_v2(self):
        from mock_ops_admin.app import app as ops_app

        client = TestClient(ops_app)
        try:
            client.post("/__admin/reset")
            client.post("/__admin/ui_version", params={"version": "v1"})
            self.assertIn("Update Order", client.get("/orders/ORD-2026-001").text)
            self.assertIn("Create Product", client.get("/products").text)
            self.assertNotIn("Global Search", client.get("/products").text)
            self.assertIn("Update Product", client.get("/products/SKU-1001").text)
            self.assertIn("Update Ticket", client.get("/tickets/TKT-501").text)

            client.post("/__admin/ui_version", params={"version": "v2"})
            self.assertIn("Save Order Changes", client.get("/orders/ORD-2026-001").text)
            self.assertIn("Add Catalog Item", client.get("/products").text)
            self.assertIn("Global Search", client.get("/products").text)
            self.assertIn("Save Product Changes", client.get("/products/SKU-1001").text)
            self.assertIn("Submit Ticket Update", client.get("/tickets/TKT-501").text)
        finally:
            client.post("/__admin/ui_version", params={"version": "v1"})


class TestReplayArgGroundingAndDashboardPhase3B(unittest.TestCase):
    def test_generate_test_case_arguments_injects_site_probe_and_trajectory(self):
        from skillweaver.explore import _extract_trajectory_hint, _generate_test_case_arguments

        captured_messages = []

        class DummyLM:
            def image_url_content_piece(self, img):
                return {"type": "text", "text": "<img/>"}

            async def __call__(self, messages, json_schema=None):
                captured_messages.extend(messages)
                return {"step_by_step_reasoning": "ok", "args": {"status": "shipped"}}

        class DummyState:
            screenshot = None

            def get_axtree_string(self):
                return "RootWebArea 'OpsAdmin'"

        hint = _extract_trajectory_hint(
            [{"python_code": "await page.get_by_role('combobox').select_option('shipped')"}]
        )
        self.assertIn("shipped", hint)

        res = asyncio.run(
            _generate_test_case_arguments(
                DummyLM(),
                DummyState(),
                {
                    "name": "update_order",
                    "args": {"page": {}, "status": {"type": "string"}},
                    "source": "async def update_order(page, status: str): ...",
                    "docstring": "",
                    "is_synchronous": False,
                },
                site_probe_summary="Order Status (select:status) options=[pending/paid/shipped/completed/refunded]",
                trajectory_hint=hint,
            )
        )
        self.assertEqual(res["args"]["status"], "shipped")
        user_text = captured_messages[1]["content"][0]["text"]
        self.assertIn("options=[pending/paid/shipped/completed/refunded]", user_text)
        self.assertIn("STRICT GROUNDING RULES", user_text)
        self.assertIn("RECENT SUCCESSFUL EXPLORATION ACTIONS", user_text)

    def test_dashboard_eval_runs_surface_self_heal_and_hotfix_events(self):
        import dashboard.app as dash_app
        import dashboard.data_loader as dash_loader

        with tempfile.TemporaryDirectory() as tmp_logs:
            logs_path = Path(tmp_logs)
            eval_dir = logs_path / "eval_exp3c_test"
            eval_dir.mkdir(parents=True)
            (eval_dir / "summary.json").write_text(
                json.dumps(
                    {
                        "kb_prefix": "logs/explore_mock_ops_v3/iter_7/kb_post",
                        "lm_name": "deepseek-flash",
                        "ui_version": "v2",
                        "retrieval_mode": "hybrid_rerank",
                        "allow_recovery": True,
                        "enable_self_heal": True,
                        "success_rate": 1.0,
                        "avg_steps": 3.0,
                        "avg_time_s": 14.2,
                        "avg_tokens": 18000.0,
                        "total_recoveries": 3,
                        "total_hotfixes": 3,
                        "healed_skills": ["ship_order"],
                        "details": [
                            {
                                "id": "task_01",
                                "success": True,
                                "steps": 2,
                                "time_s": 15.0,
                                "tokens": 12000,
                                "recovery_count": 1,
                                "hotfix_count": 1,
                            },
                            {
                                "id": "task_02",
                                "success": True,
                                "steps": 2,
                                "time_s": 8.0,
                                "tokens": 9000,
                                "recovery_count": 0,
                                "hotfix_count": 0,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (eval_dir / "hotfix_events.json").write_text(
                json.dumps(
                    [
                        {
                            "skill_name": "ship_order",
                            "applied": True,
                            "old_version": 1,
                            "new_version": 2,
                            "old_line": 'await page.get_by_role("button", name="Update Order").click()',
                            "new_locator": 'page.get_by_role("button", name="Save Order Changes")',
                            "task_id": "task_01",
                            "step": 0,
                            "reason": "Hotfixed via AST",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            with patch.object(dash_loader, "LOGS_DIR", logs_path), patch.object(dash_app, "LOGS_DIR", logs_path):
                client = TestClient(dash_app.app)
                r = client.get("/api/eval-runs")
                self.assertEqual(r.status_code, 200)
                evals = r.json()["evals"]
                self.assertEqual(len(evals), 1)
                e = evals[0]
                self.assertEqual(e["ui_version"], "v2")
                self.assertTrue(e["enable_self_heal"])
                self.assertEqual(e["total_hotfixes"], 3)
                self.assertEqual(len(e["hotfix_events"]), 1)
                self.assertEqual(e["hotfix_events"][0]["skill_name"], "ship_order")


if __name__ == "__main__":
    unittest.main()
