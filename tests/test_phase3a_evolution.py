"""Phase 3A 单元测试与集成测试：
1. AST 静态质量门控（未使用参数检查 + 显式非 None 返回回执检查）；
2. OpenViking 风格三态版本库（Draft / Verified / Deprecated + 持久化 + 回滚）；
3. Replay Gate 回放门控（静态拦截 / 动态异常与空回执拦截 / 历史回归防退化）；
4. Dashboard 三态版本加载与一键回滚 API（隔离临时目录，不污染真实 logs/）。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from skillweaver.evolution.replay_gate import ReplayCase, ReplayGate
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.knowledge_base.code_verification import (
    check_code,
    check_return_receipt,
    check_unused_parameters,
)


class TestASTQualityGates(unittest.TestCase):
    def _parse_fn(self, src: str):
        tree = ast.parse(src)
        return tree.body[0]

    def test_unused_parameters_detected(self):
        bad_src = '''
async def update_order(page, order_id: str, new_status: str):
    """Hardcodes order_id and ignores parameter."""
    await page.goto("http://127.0.0.1:8000/orders/ORD-1001")
    await page.get_by_label("Status").select_option(new_status)
    return {"status": new_status}
'''
        violations = check_unused_parameters(self._parse_fn(bad_src))
        self.assertEqual(len(violations), 1)
        self.assertIn("order_id", violations[0])

    def test_unused_parameters_allows_page_underscore_and_fstrings(self):
        good_src = '''
async def update_order(page, order_id: str, _debug: bool = False, *, remark: str = "ok"):
    """Uses all business params including f-string and kwonly."""
    await page.goto(f"http://127.0.0.1:8000/orders/{order_id}")
    return {"order_id": order_id, "remark": remark}
'''
        violations = check_unused_parameters(self._parse_fn(good_src))
        self.assertEqual(violations, [])

    def test_return_receipt_rejects_missing_bare_none_and_nested_only(self):
        missing = '''
async def f1(page, order_id: str):
    await page.goto(f"/{order_id}")
'''
        bare = '''
async def f2(page, order_id: str):
    await page.goto(f"/{order_id}")
    return
'''
        none_ret = '''
async def f3(page, order_id: str):
    await page.goto(f"/{order_id}")
    return None
'''
        nested_only = '''
async def f4(page, order_id: str):
    def _helper():
        return "inner_value"
    await page.goto(f"/{order_id}")
'''
        for src in (missing, bare, none_ret, nested_only):
            v = check_return_receipt(self._parse_fn(src))
            self.assertEqual(len(v), 1, f"Expected violation for:\n{src}")

    def test_return_receipt_accepts_explicit_value(self):
        good = '''
async def f_ok(page, order_id: str):
    await page.goto(f"/{order_id}")
    return {"ok": True, "order_id": order_id}
'''
        self.assertEqual(check_return_receipt(self._parse_fn(good)), [])

    def test_check_code_enforces_and_can_disable_quality_gates(self):
        bad_src = '''
async def approve_order(page, order_code: str):
    """Ignores order_code and has no return."""
    await page.goto("http://127.0.0.1:8000/orders")
'''
        v_enforced = check_code(
            bad_src, "", enforce_quality_gates=True, run_type_check=False
        )
        self.assertTrue(any("order_code" in x for x in v_enforced))
        self.assertTrue(any("return" in x.lower() for x in v_enforced))

        v_disabled = check_code(
            bad_src, "", enforce_quality_gates=False, run_type_check=False
        )
        self.assertEqual(v_disabled, [])


class TestVersionedSkillStore(unittest.TestCase):
    def test_lifecycle_promote_deprecate_rollback_reject_and_persist(self):
        store = VersionedSkillStore()
        v1_src = '''
async def cancel_order(page, order_code: str):
    """Cancel order v1."""
    return {"version": 1, "order_code": order_code}
'''.strip()
        v2_src = '''
async def cancel_order(page, order_code: str):
    """Cancel order v2."""
    return {"version": 2, "order_code": order_code}
'''.strip()
        v3_bad = '''
async def cancel_order(page, order_code: str):
    """Cancel order v3 draft."""
    return {"version": 3, "order_code": order_code}
'''.strip()
        v4_pending = '''
async def cancel_order(page, order_code: str):
    """Cancel order v4 pending draft."""
    return {"version": 4, "order_code": order_code}
'''.strip()

        # Submit v1 -> draft (not exported)
        sv1 = store.submit_draft("cancel_order", v1_src, reference="iter_0")
        self.assertEqual(sv1.version, 1)
        self.assertEqual(sv1.state, "draft")
        self.assertEqual(store.export_code(include_drafts=False).strip(), "")

        # Promote v1 -> verified
        store.promote("cancel_order", 1, reference="iter_0:gate")
        self.assertEqual(store.get_active_verified("cancel_order").version, 1)
        self.assertIn('"version": 1', store.export_code(include_drafts=False))

        # Submit & promote v2 -> v1 auto deprecated
        sv2 = store.submit_draft("cancel_order", v2_src, reference="iter_2")
        store.promote("cancel_order", sv2.version, reference="iter_2:gate")
        self.assertEqual(store.get_active_verified("cancel_order").version, 2)
        self.assertEqual(store.get_version("cancel_order", 1).state, "deprecated")
        self.assertEqual(store.get_version("cancel_order", 2).state, "verified")

        # Submit & reject v3 -> archived deprecated, active remains v2
        sv3 = store.submit_draft("cancel_order", v3_bad, reference="iter_3")
        store.reject_draft("cancel_order", sv3.version, reason="regression failed")
        self.assertEqual(store.get_version("cancel_order", 3).state, "deprecated")
        self.assertFalse(store.get_version("cancel_order", 3).gate_passed)
        self.assertEqual(store.get_active_verified("cancel_order").version, 2)

        # Submit v4 pending draft (un-evaluated)
        sv4 = store.submit_draft("cancel_order", v4_pending, reference="iter_4")
        self.assertEqual(sv4.state, "draft")

        # Rollback -> restores v1 verified, marks v2 deprecated
        restored = store.rollback("cancel_order", target_version=1, reason="ui_bug_in_v2")
        self.assertEqual(restored.version, 1)
        self.assertEqual(restored.state, "verified")
        self.assertEqual(store.get_version("cancel_order", 2).state, "deprecated")
        self.assertIn('"version": 1', store.export_code(include_drafts=False))

        # Persist & reload
        with tempfile.TemporaryDirectory() as tmp:
            store.save(tmp)
            self.assertTrue((Path(tmp) / "registry.json").exists())
            self.assertTrue((Path(tmp) / "verified" / "cancel_order_v1.py").exists())
            self.assertTrue((Path(tmp) / "deprecated" / "cancel_order_v2.py").exists())
            self.assertTrue((Path(tmp) / "deprecated" / "cancel_order_v3.py").exists())
            self.assertTrue((Path(tmp) / "draft" / "cancel_order_v4.py").exists())

            reloaded = VersionedSkillStore.load(tmp)
            self.assertEqual(reloaded.get_active_verified("cancel_order").version, 1)
            events = [h.event for h in reloaded.records["cancel_order"].history]
            self.assertIn("rollback", events)
            self.assertIn("rejected", events)

    def test_ingest_legacy_code(self):
        legacy = '''
async def verified_fn(page, sku: str):
    return {"sku": sku}

async def draft_fn(page, sku: str):
    return {"sku": sku}
'''
        meta = {
            "functions": {
                "verified_fn": {"version": 1, "test_count": 2},
                "draft_fn": {"version": 0, "test_count": 0},
            }
        }
        store = VersionedSkillStore()
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            store.import_knowledge_base(legacy, meta)
        self.assertEqual(store.records, {})


class TestReplayGate(unittest.TestCase):
    def test_static_ast_gate_blocks_without_calling_executor(self):
        store = VersionedSkillStore()
        bad_src = '''
async def broken_skill(page, order_code: str):
    """Unused order_code and missing return."""
    await page.goto("http://127.0.0.1:8000/orders")
'''
        sv = store.submit_draft("broken_skill", bad_src)
        calls = 0

        async def mock_exec(src, fn_name, kwargs):
            nonlocal calls
            calls += 1
            return {"output": {"ok": True}, "exception": None, "recovery_count": 0}

        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)
        report = asyncio.run(
            gate.evaluate_and_apply(
                store=store,
                skill_name="broken_skill",
                draft_version=sv.version,
                cases=[ReplayCase(name="c1", args={"order_code": "ORD-1"})],
                executor=mock_exec,
            )
        )
        self.assertFalse(report.passed)
        self.assertEqual(report.decision, "reject")
        self.assertEqual(calls, 0)
        self.assertTrue(len(report.static_violations) >= 2)
        self.assertIsNone(store.get_active_verified("broken_skill"))

    def test_dynamic_empty_receipt_exception_and_recovery_rejected(self):
        store = VersionedSkillStore()
        good_src = '''
async def restock(page, sku: str, qty: int):
    """Restock product."""
    await page.goto("http://127.0.0.1:8000/products")
    return {"sku": sku, "qty": qty}
'''
        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)

        # Case 1: returns None dynamically
        sv1 = store.submit_draft("restock", good_src)
        async def exec_none(src, fn, kw):
            return {"output": None, "exception": None, "recovery_count": 0}
        r1 = asyncio.run(
            gate.evaluate_and_apply(store, "restock", sv1.version, [ReplayCase("c1", {"sku": "SKU-1", "qty": 5})], exec_none)
        )
        self.assertFalse(r1.passed)
        self.assertIn("empty", r1.case_results[0].post_check_msg.lower())

        # Case 2: triggers locator recovery
        sv2 = store.submit_draft("restock", good_src)
        async def exec_recovery(src, fn, kw):
            return {"output": {"ok": True}, "exception": None, "recovery_count": 1}
        r2 = asyncio.run(
            gate.evaluate_and_apply(store, "restock", sv2.version, [ReplayCase("c2", {"sku": "SKU-1", "qty": 5})], exec_recovery)
        )
        self.assertFalse(r2.passed)
        self.assertIn("recovery", r2.case_results[0].post_check_msg.lower())

        # Case 3: post_check hard verifier fails
        sv3 = store.submit_draft("restock", good_src)
        async def exec_ok(src, fn, kw):
            return {"output": {"ok": True}, "exception": None, "recovery_count": 0}
        r3 = asyncio.run(
            gate.evaluate_and_apply(
                store,
                "restock",
                sv3.version,
                [ReplayCase("c3", {"sku": "SKU-1", "qty": 5}, post_check=lambda kw, out: (False, "DB stock unchanged"))],
                exec_ok,
            )
        )
        self.assertFalse(r3.passed)
        self.assertIn("DB stock unchanged", r3.case_results[0].post_check_msg)

    def test_anti_degradation_historical_regression_gate(self):
        store = VersionedSkillStore()
        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)

        v1_src = '''
async def close_ticket(page, ticket_code: str):
    """v1 handles TKT-101."""
    await page.goto("http://127.0.0.1:8000/tickets")
    return {"v": 1, "ticket_code": ticket_code}
'''
        v2_regressed = '''
async def close_ticket(page, ticket_code: str):
    """v2 handles TKT-202 but breaks TKT-101."""
    await page.goto("http://127.0.0.1:8000/tickets")
    return {"v": 2, "ticket_code": ticket_code}
'''
        # Step 1: v1 passes TKT-101 -> Promoted & saved to regression_cases
        sv1 = store.submit_draft("close_ticket", v1_src)
        async def exec_v1(src, fn, kw):
            return {"output": {"closed": kw["ticket_code"]}, "exception": None, "recovery_count": 0}
        rep1 = asyncio.run(
            gate.evaluate_and_apply(store, "close_ticket", sv1.version, [ReplayCase("case_101", {"ticket_code": "TKT-101"})], exec_v1)
        )
        self.assertTrue(rep1.passed)
        self.assertEqual(store.get_active_verified("close_ticket").version, 1)
        self.assertEqual(len(store.records["close_ticket"].regression_cases), 1)

        # Step 2: v1 still passes TKT-101, while v2 passes TKT-202 but breaks TKT-101 -> Confirmed True Regression -> REJECTED!
        sv2 = store.submit_draft("close_ticket", v2_regressed)
        async def exec_v2_regressed(src, fn, kw):
            if '"v": 2' in src and kw["ticket_code"] == "TKT-101":
                return {"output": None, "exception": "TimeoutError: selector broke on TKT-101", "recovery_count": 0}
            return {"output": {"closed": kw["ticket_code"]}, "exception": None, "recovery_count": 0}
        rep2 = asyncio.run(
            gate.evaluate_and_apply(store, "close_ticket", sv2.version, [ReplayCase("case_202", {"ticket_code": "TKT-202"})], exec_v2_regressed)
        )
        self.assertFalse(rep2.passed)
        self.assertFalse(rep2.regression_passed)
        self.assertIn("regression", rep2.reason.lower())
        self.assertEqual(store.get_active_verified("close_ticket").version, 1)
        self.assertEqual(store.get_version("close_ticket", 2).state, "deprecated")

    def test_differential_regression_prunes_stale_case_on_environment_drift(self):
        """环境改版/数据集漂移场景：v1 和 v2 在旧用例上双双失败，而 v2 通过新环境用例 -> 自动剪枝旧用例并放行 v2 晋升！"""
        store = VersionedSkillStore()
        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)

        v1_src = '''async def buy_item(page, asin: str):
    """v1 for old 144-item catalog."""
    await page.goto(f"/item/{asin}")
    return {"v": 1, "asin": asin}'''
        v2_src = '''async def buy_item(page, asin: str):
    """v2 adapted for new 1,000-item Princeton catalog."""
    await page.goto(f"/item/{asin}")
    return {"v": 2, "asin": asin}'''

        sv1 = store.submit_draft("buy_item", v1_src, reference="iter_0")
        store.promote("buy_item", sv1.version, reference="iter_0", regression_args={"asin": "B0WS01001"})
        self.assertEqual(store.records["buy_item"].regression_cases, [{"asin": "B0WS01001"}])

        # 模拟环境已切换：旧 ASIN `B0WS01001` 已下线，无论是 v1 还是 v2 跑它都会 404 失败；新 ASIN `B09BKPV8LR` 在 v2 下成功
        async def exec_drifted_env(src, fn, kw):
            if kw["asin"] == "B0WS01001":
                return {"output": None, "exception": "TimeoutError: Product B0WS01001 not found on migrated catalog", "recovery_count": 0}
            return {"output": {"bought": kw["asin"]}, "exception": None, "recovery_count": 0}

        sv2 = store.submit_draft("buy_item", v2_src, reference="iter_1_migrated")
        rep = asyncio.run(
            gate.evaluate_and_apply(
                store,
                "buy_item",
                sv2.version,
                [ReplayCase("new_p1k_case", {"asin": "B09BKPV8LR"})],
                exec_drifted_env,
            )
        )
        self.assertTrue(rep.passed)
        self.assertEqual(rep.decision, "promote")
        self.assertEqual(len(rep.pruned_regression_cases), 1)
        self.assertEqual(rep.pruned_regression_cases[0]["args"], {"asin": "B0WS01001"})
        self.assertEqual(store.get_active_verified("buy_item").version, 2)
        # 过期旧用例已被剪枝，替换为新环境有效用例
        self.assertEqual(store.records["buy_item"].regression_cases, [{"asin": "B09BKPV8LR"}])

    def test_differential_regression_still_blocks_true_regression_and_keeps_case(self):
        """真退化场景：v1 仍能通过旧用例而 v2 失败 -> 不得剪枝，严格拦截 v2 保底 v1！"""
        store = VersionedSkillStore()
        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)

        v1_src = '''async def buy_item(page, asin: str):
    """v1 stable."""
    await page.goto(f"/item/{asin}")
    return {"v": 1, "asin": asin}'''
        v2_broken = '''async def buy_item(page, asin: str):
    """v2 regressed on old asin."""
    await page.goto(f"/item/{asin}")
    return {"v": 2, "asin": asin}'''

        sv1 = store.submit_draft("buy_item", v1_src, reference="iter_0")
        store.promote("buy_item", sv1.version, reference="iter_0", regression_args={"asin": "B09BKPV8LR"})

        async def exec_true_regression(src, fn, kw):
            if '"v": 2' in src and kw["asin"] == "B09BKPV8LR":
                return {"output": None, "exception": "RuntimeError: v2 broke old flow", "recovery_count": 0}
            return {"output": {"bought": kw["asin"]}, "exception": None, "recovery_count": 0}

        sv2 = store.submit_draft("buy_item", v2_broken, reference="iter_1")
        rep = asyncio.run(
            gate.evaluate_and_apply(
                store,
                "buy_item",
                sv2.version,
                [ReplayCase("new_case", {"asin": "B09HX5CD2D"})],
                exec_true_regression,
            )
        )
        self.assertFalse(rep.passed)
        self.assertFalse(rep.regression_passed)
        self.assertEqual(rep.pruned_regression_cases, [])
        self.assertIn("Confirmed True Regression", rep.reason)
        self.assertEqual(store.get_active_verified("buy_item").version, 1)
        self.assertEqual(store.records["buy_item"].regression_cases, [{"asin": "B09BKPV8LR"}])

    def test_reflexion_repair_recovers_failed_regression_draft(self):
        from skillweaver.explore import evaluate_skill_with_reflexion_repair

        store = VersionedSkillStore()
        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)

        v1_src = '''async def search_items(page, query: str):
    """Search items."""
    await page.goto(f"/?q={query}")
    return [query]'''
        sv1 = store.submit_draft("search_items", v1_src, reference="iter_0")
        store.promote("search_items", sv1.version, reference="iter_0", regression_args={"query": "shoes"})

        # v2 新增了无默认值的必填参数 category，导致历史回归用例 {"query": "shoes"} 报 TypeError
        v2_broken = '''async def search_items(page, query: str, category: str):
    """Search items with category."""
    await page.goto(f"/?q={query}&cat={category}")
    return [query, category]'''

        # 反思修复后给 category 加上默认值 ""，兼顾新旧用例并满足 SkillWeaver 注解规范
        v3_fixed = '''async def search_items(page, query: str, category: str = ""):
    """Search items with optional category."""
    await page.goto(f"/?q={query}&cat={category}")
    return [query, category]'''

        async def mock_executor(mod_src, fn_name, kw):
            if "category: str)" in mod_src and "category" not in kw:
                return {"output": None, "exception": "TypeError: missing 1 required positional argument: 'category'", "recovery_count": 0}
            return {"output": [kw["query"], kw.get("category", "")], "exception": None, "recovery_count": 0}

        calls = []

        async def mock_lm(messages, json_schema=None, key=""):
            calls.append((key, messages))
            return {"analysis": "Restored default category=None for backward compatibility.", "fixed_code": v3_fixed}

        report, final_src, all_reports = asyncio.run(
            evaluate_skill_with_reflexion_repair(
                gate=gate,
                versioned_store=store,
                skill_name="search_items",
                initial_source=v2_broken,
                replay_args={"query": "boots", "category": "fashion"},
                executor=mock_executor,
                api_synthesis_lm=mock_lm,  # type: ignore[arg-type]
                iteration=2,
                max_repairs=1,
            )
        )
        self.assertTrue(report.passed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(all_reports), 2)
        self.assertFalse(all_reports[0]["passed"])
        self.assertTrue(all_reports[1]["passed"])
        self.assertEqual(all_reports[1]["repair_attempt"], 1)
        self.assertEqual(store.get_active_verified("search_items").version, 3)
        self.assertEqual(store.get_version("search_items", 1).state, "deprecated")
        self.assertEqual(store.get_version("search_items", 2).state, "deprecated")
        self.assertIn('category: str = ""', final_src)

    def test_reflexion_repair_exhausted_preserves_v1_verified(self):
        from skillweaver.explore import evaluate_skill_with_reflexion_repair

        store = VersionedSkillStore()
        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)

        v1_src = '''async def search_items(page, query: str):
    """Search items."""
    await page.goto(f"/?q={query}")
    return [query]'''
        sv1 = store.submit_draft("search_items", v1_src, reference="iter_0")
        store.promote("search_items", sv1.version, reference="iter_0", regression_args={"query": "shoes"})

        v2_broken = '''async def search_items(page, query: str):
    """Broken v2."""
    await page.goto(f"/?q={query}")
    return []'''

        v3_still_broken = '''async def search_items(page, query: str):
    """Still broken v3."""
    await page.goto(f"/?q={query}&retry=1")
    return []'''

        async def mock_executor(mod_src, fn_name, kw):
            return {"output": [], "exception": None, "recovery_count": 0}

        async def mock_lm(messages, json_schema=None, key=""):
            return {"analysis": "Attempted fix.", "fixed_code": v3_still_broken}

        report, _, all_reports = asyncio.run(
            evaluate_skill_with_reflexion_repair(
                gate=gate,
                versioned_store=store,
                skill_name="search_items",
                initial_source=v2_broken,
                replay_args={"query": "boots"},
                executor=mock_executor,
                api_synthesis_lm=mock_lm,  # type: ignore[arg-type]
                iteration=3,
                max_repairs=1,
            )
        )
        self.assertFalse(report.passed)
        self.assertEqual(len(all_reports), 2)
        # 修复仍失败时，v1 Verified 毫发无损！
        self.assertEqual(store.get_active_verified("search_items").version, 1)
        self.assertEqual(store.get_version("search_items", 2).state, "deprecated")
        self.assertEqual(store.get_version("search_items", 3).state, "deprecated")


class TestDashboardPhase3AAPI(unittest.TestCase):
    def test_versioned_store_loading_and_one_click_rollback_api(self):
        import dashboard.app as dash_app
        import dashboard.data_loader as dash_loader

        with tempfile.TemporaryDirectory() as tmp_logs:
            logs_path = Path(tmp_logs)
            run_dir = logs_path / "explore_phase3a_test"
            iter0 = run_dir / "iter_0"
            iter0.mkdir(parents=True)

            (run_dir / "explore_params.json").write_text(
                json.dumps(
                    {
                        "agent_lm_name": "deepseek-flash",
                        "enable_ast_quality_gate": True,
                        "enable_replay_gate": True,
                    }
                ),
                encoding="utf-8",
            )
            (iter0 / "task.json").write_text(
                json.dumps({"type": "explore", "task": "Cancel an order"}), encoding="utf-8"
            )
            (iter0 / "success_check.json").write_text(
                json.dumps({"success": True, "step_by_step_reasoning": "Done"}), encoding="utf-8"
            )

            # Build a VersionedSkillStore with v1 (Deprecated), v2 (Verified), plus a rejected Draft skill
            store = VersionedSkillStore()
            v1_src = 'async def cancel_order(page, order_id: str):\n    """v1"""\n    return {"v": 1, "id": order_id}\n'
            v2_src = 'async def cancel_order(page, order_id: str):\n    """v2"""\n    return {"v": 2, "id": order_id}\n'
            bad_src = 'async def bad_draft(page, sku: str):\n    """draft"""\n    return None\n'

            store.submit_draft("cancel_order", v1_src, reference="iter_0")
            store.promote("cancel_order", 1, reference="iter_0:gate")
            store.submit_draft("cancel_order", v2_src, reference="iter_0")
            store.promote("cancel_order", 2, reference="iter_0:gate")
            store.submit_draft("bad_draft", bad_src, reference="iter_0")
            store.reject_draft("bad_draft", 1, reason="Static AST gate failed: missing return")
            store.save(run_dir / "skill_store")

            (iter0 / "kb_post_code.py").write_text(store.export_code(include_drafts=False), encoding="utf-8")
            (iter0 / "kb_post_metadata.json").write_text(
                json.dumps({"global_version": 2, "functions": {"cancel_order": {"version": 2, "test_count": 2, "events": []}}}),
                encoding="utf-8",
            )
            (iter0 / "replay_gate.json").write_text(
                json.dumps(
                    [
                        {"skill_name": "cancel_order", "version": 2, "passed": True, "decision": "promote"},
                        {"skill_name": "bad_draft", "version": 1, "passed": False, "decision": "reject", "static_violations": ["missing return"]},
                    ]
                ),
                encoding="utf-8",
            )

            with patch.object(dash_loader, "LOGS_DIR", logs_path), patch.object(dash_app, "LOGS_DIR", logs_path):
                client = TestClient(dash_app.app)

                # 1. Inspect explore run detail
                r = client.get("/api/explore-runs/explore_phase3a_test")
                self.assertEqual(r.status_code, 200)
                data = r.json()
                self.assertTrue(data["has_versioned_store"])
                self.assertEqual(data["summary"]["replay_gate_promoted"], 1)
                self.assertEqual(data["summary"]["replay_gate_rejected"], 1)
                # cancel_order v1 (superseded -> deprecated) + bad_draft v1 (rejected -> deprecated) = 2
                self.assertEqual(data["summary"]["deprecated_versions"], 2)

                skill_names = {s["name"]: s for s in data["skills"]}
                self.assertIn("cancel_order", skill_names)
                self.assertIn("bad_draft", skill_names)
                self.assertEqual(skill_names["cancel_order"]["status"], "Verified")
                self.assertEqual(skill_names["cancel_order"]["version"], 2)
                self.assertEqual(skill_names["bad_draft"]["status"], "Deprecated")

                fkeys = {f["key"]: f for f in data["feature_diff"]}
                self.assertTrue(fkeys["enable_ast_quality_gate"]["enabled"])
                self.assertTrue(fkeys["enable_replay_gate"]["enabled"])

                # 2. One-click rollback cancel_order v2 -> v1
                rb = client.post(
                    "/api/explore-runs/explore_phase3a_test/rollback",
                    json={"skill_name": "cancel_order", "target_version": 1, "reason": "test_ui_rollback"},
                )
                self.assertEqual(rb.status_code, 200)
                self.assertEqual(rb.json()["restored_version"], 1)

                # Verify kb_post_code.py synced to v1 and rollback_count incremented
                synced_code = (iter0 / "kb_post_code.py").read_text(encoding="utf-8")
                self.assertIn('"v": 1', synced_code)

                r2 = client.get("/api/explore-runs/explore_phase3a_test")
                d2 = r2.json()
                self.assertEqual(d2["summary"]["rollback_count"], 1)
                co = next(s for s in d2["skills"] if s["name"] == "cancel_order")
                self.assertEqual(co["version"], 1)
                self.assertEqual(co["status"], "Verified")


class TestNoveltyGate(unittest.TestCase):
    def setUp(self):
        from skillweaver.evolution.novelty_gate import NoveltyGate
        from skillweaver.retrieval.hybrid_router import OfflineFallbackDenseBackend

        self.gate = NoveltyGate(
            dup_threshold=0.70,
            dense_backend=OfflineFallbackDenseBackend(),
        )
        self.search_src = '''async def search_products(page, query: str, max_pages: int = 3):
    """Search the WebShop catalog for query and return matching products with asin, title, and price."""
    await page.goto("/")
    await page.get_by_role("textbox", name="Search").fill(query)
    await page.get_by_role("button", name="Search").click()
    await page.wait_for_load_state("networkidle")
    await page.goto(f"/search_results?q={query}&page={max_pages}")
    text = await page.get_by_role("main").inner_text()
    return [text]'''
        self.buy_src = '''async def buy_product_with_options(page, product_asin: str, option_label: str):
    """Open an item page by ASIN, select required option button, and click Buy Now to finish on /done."""
    await page.goto(f"/item/{product_asin}")
    await page.get_by_role("button", name=option_label, exact=True).click()
    await page.get_by_role("button", name="Buy Now", exact=True).click()
    await page.wait_for_load_state("networkidle")
    return await page.get_by_role("main").inner_text()'''
        self.verified = [
            {
                "name": "search_products",
                "args": {"page": {}, "query": {"type": "string"}, "max_pages": {"type": "integer"}},
                "docstring": "Search the WebShop catalog for query and return matching products with asin, title, and price.",
                "source": self.search_src,
            },
            {
                "name": "buy_product_with_options",
                "args": {"page": {}, "product_asin": {"type": "string"}, "option_label": {"type": "string"}},
                "docstring": "Open an item page by ASIN, select required option button, and click Buy Now to finish on /done.",
                "source": self.buy_src,
            },
        ]

    def test_default_dense_backend_load_failure_is_propagated(self):
        from unittest.mock import patch
        from skillweaver.retrieval.hybrid_router import FastEmbedDenseBackend
        from skillweaver.evolution.novelty_gate import NoveltyGate

        gate = NoveltyGate()
        with patch.object(FastEmbedDenseBackend, "_ensure_loaded", side_effect=RuntimeError("model unavailable")):
            with self.assertRaisesRegex(RuntimeError, "model unavailable"):
                gate.evaluate_module(self.buy_src.replace("buy_product_with_options", "buy_another_product"), self.verified)

    def test_layer1_blocks_zero_param_parasite_and_thin_wrapper(self):
        # 复现 explore_webshop_v5 的寄生技能 get_shopping_instructions(page)
        parasite = '''async def get_shopping_instructions(page):
    """Read the shopping instruction text shown on the homepage."""
    await page.goto("/")
    return await page.get_by_role("main").inner_text()'''
        decs = self.gate.evaluate_module(parasite, self.verified)
        self.assertEqual(len(decs), 1)
        self.assertFalse(decs[0].passed)
        self.assertEqual(decs[0].decision, "BLOCK_LOW_VALUE")
        self.assertIn("BLOCK_LOW_VALUE", decs[0].retry_guidance)

        # 单行薄套壳
        wrapper = '''async def quick_search_alias(page, query: str):
    """Alias wrapper around search_products."""
    return await search_products(page, query)'''
        decs_w = self.gate.evaluate_module(wrapper, self.verified)
        self.assertEqual(len(decs_w), 1)
        self.assertFalse(decs_w[0].passed)
        self.assertEqual(decs_w[0].decision, "BLOCK_LOW_VALUE")
        self.assertEqual(decs_w[0].matched_skill, "search_products")

    def test_layer2_blocks_near_duplicate_and_allows_upgrade_and_composite(self):
        # 1) 高度重合近义分身（S_dup >= 0.70）-> BLOCK_DUPLICATE 并附带合并升级引导
        near_dup = '''async def search_catalog_products(page, query: str, max_pages: int = 3):
    """Search the WebShop catalog for query and return matching products with asin, title, and price."""
    await page.goto("/")
    await page.get_by_role("textbox", name="Search").fill(query)
    await page.get_by_role("button", name="Search").click()
    await page.wait_for_load_state("networkidle")
    await page.goto(f"/search_results?q={query}&page={max_pages}")
    text = await page.get_by_role("main").inner_text()
    return [text]'''
        d_dup = self.gate.evaluate_module(near_dup, self.verified)[0]
        self.assertFalse(d_dup.passed)
        self.assertEqual(d_dup.decision, "BLOCK_DUPLICATE")
        self.assertGreaterEqual(d_dup.s_dup, 0.70)
        self.assertEqual(d_dup.matched_skill, "search_products")
        self.assertIn("search_products", d_dup.retry_guidance)
        self.assertIn("Reuse existing skills or split", d_dup.retry_guidance)
        self.assertIn("distinguishing ReplayGate case", d_dup.retry_guidance)

        # 2) 同名函数原地升级（v1 -> v2）-> ALLOW_UPGRADE 直接放行给 ReplayGate
        d_upg = self.gate.evaluate_module(self.search_src, self.verified)[0]
        self.assertTrue(d_upg.passed)
        self.assertEqual(d_upg.decision, "ALLOW_UPGRADE")

        # 3) Composition alone receives no score discount.
        composite = '''async def buy_cheapest_matching_product(page, query: str, option_label: str, max_price: float):
    """Search catalog, filter items under max_price, pick cheapest candidate, select option, and purchase."""
    items = await search_products(page, query, max_pages=3)
    best_asin = items[0] if items and max_price > 0 else "B000000001"
    receipt = await buy_product_with_options(page, best_asin, option_label)
    return {"asin": best_asin, "receipt": receipt}'''
        d_comp = self.gate.evaluate_module(composite, self.verified)[0]
        self.assertTrue(d_comp.passed, f"Composite workflow should be allowed, got: {d_comp}")
        self.assertEqual(d_comp.decision, "ALLOW_NEW")
        self.assertEqual(d_comp.composition_bonus, 0.0)
        self.assertLess(d_comp.s_dup, 0.70)

    def test_knowledge_base_update_retry_guides_merge_or_skip(self):
        from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

        # Scenario A: 第 1 次生成冗余分身被拦 -> retry_messages 收到相似签名 -> 第 2 次改为原地升级 search_products 通过
        kb = KnowledgeBase(code=self.search_src)
        kb.metadata["functions"]["search_products"] = {"version": 1, "test_count": 1, "events": []}

        dup_code = '''async def search_catalog_products(page, query: str, max_pages: int = 3):
    """Search the WebShop catalog for query and return matching products with asin, title, and price."""
    await page.goto("/")
    await page.get_by_role("textbox", name="Search").fill(query)
    await page.get_by_role("button", name="Search").click()
    await page.wait_for_load_state("networkidle")
    await page.goto(f"/search_results?q={query}&page={max_pages}")
    text = await page.get_by_role("main").inner_text()
    return [text]'''
        upgraded_code = '''async def search_products(page, query: str, max_pages: int = 3, min_price: float = 0.0):
    """Search the WebShop catalog for query with optional min_price filter."""
    await page.goto("/")
    await page.get_by_role("textbox", name="Search").fill(query)
    await page.get_by_role("button", name="Search").click()
    await page.wait_for_load_state("networkidle")
    await page.goto(f"/search_results?q={query}&page={max_pages}")
    text = await page.get_by_role("main").inner_text()
    return [text] if min_price >= 0 else []'''

        seen_prompts = []

        async def mock_lm_merge(messages, json_schema=None, key=""):
            if key == "novelty_capability_review":
                return {"review": '{"add": false, "rationale": "reuse the existing skill", "cases": []}'}
            seen_prompts.append(messages)
            if len(seen_prompts) == 1:
                return {"step_by_step_reasoning": "New search fn", "python_code": dup_code}
            return {"step_by_step_reasoning": "Upgrade search_products in place", "python_code": upgraded_code}

        diag = asyncio.run(
            kb.update(
                lm=mock_lm_merge,  # type: ignore[arg-type]
                task={"type": "explore", "task": "search shoes"},
                trajectory_string="step 0",
                reference="iter_2",
                apply_immediately=False,
                enforce_quality_gates=True,
                enable_novelty_gate=True,
                novelty_gate=self.gate,
            )
        )
        self.assertEqual(len(seen_prompts), 2)
        self.assertIn("BLOCK_DUPLICATE", seen_prompts[1][-1]["content"])
        self.assertIn("search_products", seen_prompts[1][-1]["content"])
        self.assertEqual(diag["static_violations"], [])
        self.assertIn("async def search_products(", diag["candidate_code"])
        self.assertEqual(diag["novelty_gate"][-1][0]["decision"], "ALLOW_UPGRADE")

        # Scenario B: 第 1 次生成寄生废壳被拦 -> 第 2 次模型选择 Option (B) 返回空代码 -> 零污染优雅跳过
        calls_b = 0

        async def mock_lm_skip(messages, json_schema=None, key=""):
            nonlocal calls_b
            calls_b += 1
            if calls_b == 1:
                return {
                    "step_by_step_reasoning": "Read instructions",
                    "python_code": 'async def get_shopping_instructions(page):\n    """Read instruction."""\n    await page.goto("/")\n    return await page.get_by_role("main").inner_text()',
                }
            return {"step_by_step_reasoning": "No new capability needed", "python_code": ""}

        diag_b = asyncio.run(
            kb.update(
                lm=mock_lm_skip,  # type: ignore[arg-type]
                task={"type": "explore", "task": "check home"},
                trajectory_string="step 0",
                reference="iter_3",
                apply_immediately=False,
                enforce_quality_gates=True,
                enable_novelty_gate=True,
                novelty_gate=self.gate,
            )
        )
        self.assertEqual(calls_b, 2)
        self.assertEqual(diag_b["candidate_code"], "")
        self.assertEqual(diag_b["static_violations"], [])


if __name__ == "__main__":
    unittest.main()
