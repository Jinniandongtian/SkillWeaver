"""Phase 4A 单元测试与集成测试：
1. Pydantic v2 SchemaGuard 动态参数契约校验；
2. SafetyGate 风险分级与 audit / dry_run / strict 三策略拦截；
3. FastPathExecutor 0-Vision 纯文本快路径、安全拦截与自动降级 Slow Path；
4. KV-Cache 友好多轮上下文前缀字节级不变性 + cached_tokens 埋点；
5. Legacy-Web-to-MCP 自愈网关（JSON-RPC 2.0 握手 / tools/list / tools/call / 透明 AST 热修升级 v1->v2）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from skillweaver.agent import (
    build_kv_cache_friendly_messages,
    codegen_action_to_string,
    codegen_do,
    compact_output_for_prompt,
    compute_epoch_mask_cutoff,
    offload_large_action_result,
)
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.execution.fast_path import (
    FastPathExecutor,
    classify_parameter_observability,
)
from skillweaver.execution.safety_gate import (
    SafetyPolicy,
    classify_skill_risk,
    evaluate_safety_policy,
    is_irreversible_commit_skill,
)
from skillweaver.execution.schema_guard import build_skill_json_schema, validate_skill_arguments
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.lm import _prepare_messages
from skillweaver.mcp_server import SkillWeaverMCPGateway, create_mcp_http_app
from skillweaver.util.perfmon import PerformanceMonitoring


SAMPLE_PRODUCT_SKILL = '''async def update_product_pricing(page, sku: str, price: float, stock: int, discount_percent: int = 0):
    """Update product price, stock and discount."""
    await page.goto("/products")
    return {"sku": sku, "price": price, "stock": stock, "discount_percent": discount_percent}
'''

SAMPLE_SHIP_SKILL = '''async def ship_order_with_tracking(page, order_number: str, tracking_number: str, status: str = "shipped"):
    """Mark an order as shipped with tracking number."""
    await page.goto("/orders")
    await page.get_by_role("row").filter(has_text=order_number).get_by_role("link", name="Edit").click()
    await page.get_by_role("combobox", name="Order Status").select_option(status)
    await page.get_by_role("textbox", name="Tracking Number").fill(tracking_number)
    await page.get_by_role("button", name="Update Order").click()
    return {"order_number": order_number, "tracking_number": tracking_number, "status": status}
'''

SAMPLE_TICKET_SKILL = '''async def update_after_sales_ticket(page, ticket_number: str, assignee: str, status: str, refund_linked_order: bool = False):
    """Update ticket and optionally refund linked order."""
    await page.goto("/tickets")
    return {"ticket_number": ticket_number, "assignee": assignee, "status": status, "refund": refund_linked_order}
'''


class TestSchemaGuardAndSafetyGate(unittest.TestCase):
    def test_pydantic_schema_valid_and_domain_violations(self):
        ok = validate_skill_arguments(
            SAMPLE_PRODUCT_SKILL,
            {"sku": "SKU-1001", "price": 149.99, "stock": 25, "discount_percent": 15},
        )
        self.assertTrue(ok.valid, ok.errors)
        self.assertEqual(ok.validated_args["stock"], 25)

        # Out-of-range discount (>90), negative stock, zero price, empty SKU, extra field
        bad_disc = validate_skill_arguments(
            SAMPLE_PRODUCT_SKILL, {"sku": "SKU-1001", "price": 100, "stock": 10, "discount_percent": 95}
        )
        self.assertFalse(bad_disc.valid)
        self.assertTrue(any("discount" in e for e in bad_disc.errors))

        bad_stock = validate_skill_arguments(
            SAMPLE_PRODUCT_SKILL, {"sku": "SKU-1001", "price": 100, "stock": -3}
        )
        self.assertFalse(bad_stock.valid)

        bad_price = validate_skill_arguments(
            SAMPLE_PRODUCT_SKILL, {"sku": "SKU-1001", "price": 0, "stock": 10}
        )
        self.assertFalse(bad_price.valid)

        bad_empty = validate_skill_arguments(
            SAMPLE_PRODUCT_SKILL, {"sku": "   ", "price": 10, "stock": 5}
        )
        self.assertFalse(bad_empty.valid)

        bad_extra = validate_skill_arguments(
            SAMPLE_PRODUCT_SKILL, {"sku": "SKU-1001", "price": 10, "stock": 5, "hallucinated_param": 1}
        )
        self.assertFalse(bad_extra.valid)

        schema = build_skill_json_schema(SAMPLE_PRODUCT_SKILL)
        self.assertEqual(schema["type"], "object")
        self.assertFalse(schema["additionalProperties"])
        self.assertIn("sku", schema["required"])
        self.assertNotIn("discount_percent", schema["required"])

    def test_safety_gate_risk_levels_and_policies(self):
        r_read, _ = classify_skill_risk("list_paid_orders", kwargs={})
        self.assertEqual(r_read, "read_only")

        r_std, _ = classify_skill_risk("ship_order_with_tracking", kwargs={"status": "shipped"})
        self.assertEqual(r_std, "standard_write")

        r_high, reasons = classify_skill_risk(
            "update_after_sales_ticket", kwargs={"refund_linked_order": True}
        )
        self.assertEqual(r_high, "high_risk_write")
        self.assertTrue(any("refund" in r.lower() for r in reasons))

        d_audit = evaluate_safety_policy("apply_category_discount", kwargs={"discount_percent": 50}, policy="audit")
        self.assertTrue(d_audit.allowed)
        self.assertEqual(d_audit.action, "allowed_with_audit")

        d_dry = evaluate_safety_policy("apply_category_discount", kwargs={"discount_percent": 50}, policy="dry_run")
        self.assertFalse(d_dry.allowed)
        self.assertEqual(d_dry.action, "dry_run_blocked")

        d_strict = evaluate_safety_policy("update_after_sales_ticket", kwargs={"refund_linked_order": True}, policy="strict")
        self.assertFalse(d_strict.allowed)
        self.assertEqual(d_strict.action, "blocked_requires_approval")

        # Irreversible e-commerce commit classification & read-only non-false-positives
        irrev_buy, _ = is_irreversible_commit_skill("buy_cheapest_across_queries", kwargs={})
        self.assertTrue(irrev_buy)
        self.assertEqual(classify_skill_risk("buy_cheapest_across_queries", kwargs={})[0], "high_risk_write")

        self.assertFalse(is_irreversible_commit_skill("configure_product_options", kwargs={"buy": False})[0])
        self.assertTrue(is_irreversible_commit_skill("configure_product_options", kwargs={"buy": True})[0])

        self.assertFalse(is_irreversible_commit_skill("audit_product_options", kwargs={})[0])
        self.assertEqual(classify_skill_risk("audit_product_options", kwargs={})[0], "read_only")
        self.assertFalse(is_irreversible_commit_skill("get_product_profile", kwargs={"audit_buy_now": True})[0])
        self.assertEqual(
            classify_skill_risk("batch_check_product_titles_for_price_and_availability", kwargs={})[0],
            "read_only",
        )


class TestFastPathExecutor(unittest.TestCase):
    def _make_kb_and_fns(self, test_count: int = 1):
        kb = KnowledgeBase(code=SAMPLE_SHIP_SKILL + "\n\n" + SAMPLE_TICKET_SKILL)
        kb.metadata["functions"]["ship_order_with_tracking"] = {"version": 1, "test_count": test_count, "events": []}
        kb.metadata["functions"]["update_after_sales_ticket"] = {"version": 1, "test_count": test_count, "events": []}
        fns = kb.get_functions(force_return_all=True)
        return kb, fns

    def test_fast_path_skips_draft_and_low_confidence(self):
        kb_draft, fns_draft = self._make_kb_and_fns(test_count=0)
        fp = FastPathExecutor(min_rerank_prob=0.70)
        cand, _, reason = fp.select_candidate(
            [fns_draft[0]], {"candidates": [{"name": fns_draft[0]["name"], "rerank_prob": 0.95}]}, kb_draft
        )
        self.assertIsNone(cand)
        self.assertIn("unverified", reason.lower())

        kb_ver, fns_ver = self._make_kb_and_fns(test_count=1)
        cand2, _, reason2 = fp.select_candidate(
            [fns_ver[0]], {"candidates": [{"name": fns_ver[0]["name"], "rerank_prob": 0.50}]}, kb_ver
        )
        self.assertIsNone(cand2)
        self.assertIn("rerank_prob", reason2)

    def test_fast_path_zero_vision_success_and_strict_safety_block(self):
        kb, fns = self._make_kb_and_fns(test_count=1)
        ship_fn = next(f for f in fns if f["name"] == "ship_order_with_tracking")
        ticket_fn = next(f for f in fns if f["name"] == "update_after_sales_ticket")

        seen_messages = []

        class DummyLM:
            def __init__(self, reply):
                self.reply = reply

            async def __call__(self, messages, json_schema=None, key="general"):
                seen_messages.append(messages)
                return self.reply

        # 1. Successful 1-step Fast Path (verify 0 image_url sent!)
        lm_ok = DummyLM(
            {
                "can_handle_in_one_call": True,
                "reason": "All args explicit",
                "args": {"order_number": "ORD-2026-001", "tracking_number": "SF999001", "status": "shipped"},
            }
        )
        fake_exec_res = {
            "output": {"order_number": "ORD-2026-001", "status": "shipped"},
            "exception": None,
            "warnings": [],
            "stdout": "ok",
            "recovery_results": [],
        }
        with tempfile.TemporaryDirectory() as tmp, patch(
            "skillweaver.execution.fast_path.codegen_do", new=AsyncMock(return_value=fake_exec_res)
        ):
            fp = FastPathExecutor(min_rerank_prob=0.70, safety_policy="audit")
            res = asyncio.run(
                fp.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_ok,  # type: ignore
                    task_string="Ship ORD-2026-001 with SF999001",
                    knowledge_base=kb,
                    visible_functions=[ship_fn],
                    retrieval_trace={"candidates": [{"name": "ship_order_with_tracking", "rerank_prob": 0.92}]},
                    store_dir=tmp,
                )
            )
            self.assertTrue(res.succeeded)
            self.assertFalse(res.fallback_to_slow)
            self.assertIn("ORD-2026-001", res.final_answer)
            # Verify 0 Vision Tokens: user content is pure string, no image_url
            self.assertIsInstance(seen_messages[-1][1]["content"], str)

        # 2. Strict SafetyGate blocks refund BEFORE touching browser
        lm_refund = DummyLM(
            {
                "can_handle_in_one_call": True,
                "reason": "Refund requested",
                "args": {
                    "ticket_number": "TKT-501",
                    "assignee": "ops_kai",
                    "status": "resolved",
                    "refund_linked_order": True,
                },
            }
        )
        mock_do = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp, patch("skillweaver.execution.fast_path.codegen_do", new=mock_do):
            fp_strict = FastPathExecutor(min_rerank_prob=0.70, safety_policy="strict")
            res_blk = asyncio.run(
                fp_strict.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_refund,  # type: ignore
                    task_string="Resolve TKT-501 and refund order",
                    knowledge_base=kb,
                    visible_functions=[ticket_fn],
                    retrieval_trace={"candidates": [{"name": "update_after_sales_ticket", "rerank_prob": 0.91}]},
                    store_dir=tmp,
                )
            )
            self.assertTrue(res_blk.blocked_by_safety)
            self.assertFalse(res_blk.succeeded)
            mock_do.assert_not_awaited()

    def test_fast_path_epistemic_commit_gate_blocks_ungrounded_blind_purchase(self):
        buy_across_src = '''async def buy_cheapest_across_queries(
    page,
    queries,
    max_price=None,
    required_options=None,
    required_features=None,
):
    """Search several queries and buy the cheapest matching product."""
    return {"bought": True}
'''
        buy_exact_src = '''async def buy_multiple_exact_titled_products(
    page,
    product_titles,
    required_options_by_title=None,
):
    """Buy exact-titled WebShop products."""
    return {"purchased_count": 1}
'''
        configure_src = '''async def configure_product_options(
    page,
    product_query: str,
    required_options,
    buy: bool = False,
):
    """Select options and optionally buy when buy=True."""
    return {"configured": True, "bought": buy}
'''
        buy_asin_src = '''async def buy_product_with_options(
    page,
    product_asin: str,
    options=None,
):
    """Open product_asin and click Buy Now."""
    return {"bought": True, "asin": product_asin}
'''
        tiers = classify_parameter_observability(buy_across_src)
        self.assertEqual(tiers["queries"], "task_explicit")
        self.assertEqual(tiers["max_price"], "task_explicit")
        self.assertEqual(tiers["required_options"], "page_affordance")
        self.assertEqual(tiers["required_features"], "page_content_filter")

        kb = KnowledgeBase(
            code="\n\n".join([buy_across_src, buy_exact_src, configure_src, buy_asin_src])
        )
        for name in (
            "buy_cheapest_across_queries",
            "buy_multiple_exact_titled_products",
            "configure_product_options",
            "buy_product_with_options",
        ):
            kb.metadata["functions"][name] = {"version": 1, "test_count": 1, "events": []}
        fns = {f["name"]: f for f in kb.get_functions(force_return_all=True)}

        class DummyLM:
            def __init__(self, reply):
                self.reply = reply

            async def __call__(self, messages, json_schema=None, key="general"):
                return self.reply

        fp = FastPathExecutor(min_rerank_prob=0.70, safety_policy="audit")

        # 1. ws_p1k_0302 case: required_options=None loophole on irreversible search-and-buy -> deferred!
        lm_omit_opt = DummyLM(
            {
                "can_handle_in_one_call": True,
                "is_irreversible_commit": True,
                "has_unobserved_ui_options": False,
                "ungrounded_constraints": [],
                "reason": "Trying with required_options=None",
                "args": {
                    "queries": ["blue diamond almonds pecan"],
                    "max_price": 40.0,
                    "required_options": None,
                    "required_features": ["gluten free", "pecan"],
                },
            }
        )
        mock_do = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp, patch("skillweaver.execution.fast_path.codegen_do", new=mock_do):
            r1 = asyncio.run(
                fp.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_omit_opt,  # type: ignore
                    task_string="WebShop Shopping Task: place order for a pack of 12 blue diamond almonds that is gluten free and has the pecan flavor and price lower than $40.00.",
                    knowledge_base=kb,
                    visible_functions=[fns["buy_cheapest_across_queries"]],
                    retrieval_trace={"candidates": [{"name": "buy_cheapest_across_queries", "rerank_prob": 0.95}]},
                    store_dir=tmp,
                )
            )
            self.assertFalse(r1.succeeded)
            self.assertTrue(r1.fallback_to_slow)
            self.assertIn("EpistemicCommitGate", r1.fallback_reason)
            self.assertIsNotNone(r1.epistemic_gate)
            self.assertIn("required_options", r1.epistemic_gate["ungrounded_params"])
            mock_do.assert_not_awaited()

        # 2. ws_p1k_0305 case: guessed required_options on Step 0 without seeing item page -> deferred!
        lm_guess_opt = DummyLM(
            {
                "can_handle_in_one_call": True,
                "is_irreversible_commit": True,
                "has_unobserved_ui_options": False,
                "ungrounded_constraints": [],
                "reason": "Guessing button labels",
                "args": {
                    "queries": ["men's black loafers"],
                    "max_price": 40.0,
                    "required_options": ["10.5", "Black"],
                    "required_features": ["rubber sole"],
                },
            }
        )
        mock_do2 = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp, patch("skillweaver.execution.fast_path.codegen_do", new=mock_do2):
            r2 = asyncio.run(
                fp.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_guess_opt,  # type: ignore
                    task_string="WebShop Shopping Task: men's size 10.5 black loafers under $40.00.",
                    knowledge_base=kb,
                    visible_functions=[fns["buy_cheapest_across_queries"]],
                    retrieval_trace={"candidates": [{"name": "buy_cheapest_across_queries", "rerank_prob": 0.94}]},
                    store_dir=tmp,
                )
            )
            self.assertFalse(r2.succeeded)
            self.assertTrue(r2.fallback_to_slow)
            self.assertIn("required_options", r2.epistemic_gate["ungrounded_params"])
            mock_do2.assert_not_awaited()

        # 3. ws_p1k_0307 case: fabricated exact catalog product title -> deferred!
        lm_exact = DummyLM(
            {
                "can_handle_in_one_call": True,
                "is_irreversible_commit": True,
                "has_unobserved_ui_options": False,
                "ungrounded_constraints": [],
                "reason": "Fabricated title",
                "args": {
                    "product_titles": ["niuta 2 pack hair towel wrap for dry hair"],
                    "required_options_by_title": {"niuta 2 pack hair towel wrap for dry hair": ["pink"]},
                },
            }
        )
        mock_do3 = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp, patch("skillweaver.execution.fast_path.codegen_do", new=mock_do3):
            r3 = asyncio.run(
                fp.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_exact,  # type: ignore
                    task_string="WebShop Shopping Task: i want a pink niuta 2 pack hair towel wrap for dry hair under $10.00.",
                    knowledge_base=kb,
                    visible_functions=[fns["buy_multiple_exact_titled_products"]],
                    retrieval_trace={"candidates": [{"name": "buy_multiple_exact_titled_products", "rerank_prob": 0.91}]},
                    store_dir=tmp,
                )
            )
            self.assertFalse(r3.succeeded)
            self.assertTrue(r3.fallback_to_slow)
            self.assertIn("product_titles", r3.epistemic_gate["ungrounded_params"])
            mock_do3.assert_not_awaited()

        # 4. configure_product_options(buy=False) is non-irreversible -> allowed in FastPath; buy=True -> deferred!
        fake_ok = {"output": {"configured": True, "bought": False}, "exception": None, "warnings": [], "stdout": "", "recovery_results": []}
        lm_cfg_ro = DummyLM(
            {
                "can_handle_in_one_call": True,
                "is_irreversible_commit": False,
                "has_unobserved_ui_options": True,
                "ungrounded_constraints": [],
                "reason": "Read-only option staging",
                "args": {"product_query": "almonds", "required_options": ["pecan"], "buy": False},
            }
        )
        with tempfile.TemporaryDirectory() as tmp, patch(
            "skillweaver.execution.fast_path.codegen_do", new=AsyncMock(return_value=fake_ok)
        ) as mock_do4:
            r4 = asyncio.run(
                fp.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_cfg_ro,  # type: ignore
                    task_string="Check pecan option on almonds",
                    knowledge_base=kb,
                    visible_functions=[fns["configure_product_options"]],
                    retrieval_trace={"candidates": [{"name": "configure_product_options", "rerank_prob": 0.93}]},
                    store_dir=tmp,
                )
            )
            self.assertTrue(r4.succeeded)
            self.assertFalse(r4.fallback_to_slow)
            mock_do4.assert_awaited_once()

        lm_cfg_buy = DummyLM(
            {
                "can_handle_in_one_call": True,
                "is_irreversible_commit": False,  # even if LLM lies, deterministic gate catches buy=True!
                "has_unobserved_ui_options": False,
                "ungrounded_constraints": [],
                "reason": "Trying buy=True directly",
                "args": {"product_query": "almonds", "required_options": ["pecan"], "buy": True},
            }
        )
        mock_do5 = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp, patch("skillweaver.execution.fast_path.codegen_do", new=mock_do5):
            r5 = asyncio.run(
                fp.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_cfg_buy,  # type: ignore
                    task_string="Buy almonds with pecan flavor",
                    knowledge_base=kb,
                    visible_functions=[fns["configure_product_options"]],
                    retrieval_trace={"candidates": [{"name": "configure_product_options", "rerank_prob": 0.93}]},
                    store_dir=tmp,
                )
            )
            self.assertFalse(r5.succeeded)
            self.assertTrue(r5.fallback_to_slow)
            self.assertTrue(r5.epistemic_gate["is_irreversible_commit"])
            mock_do5.assert_not_awaited()

        # 5. Direct ASIN verbatim in task text with no option variants -> grounded & allowed!
        lm_asin = DummyLM(
            {
                "can_handle_in_one_call": True,
                "is_irreversible_commit": True,
                "has_unobserved_ui_options": False,
                "ungrounded_constraints": [],
                "reason": "Exact ASIN stated in task, no options required",
                "args": {"product_asin": "B09N9T673Q", "options": []},
            }
        )
        fake_asin_ok = {"output": {"bought": True, "asin": "B09N9T673Q"}, "exception": None, "warnings": [], "stdout": "", "recovery_results": []}
        with tempfile.TemporaryDirectory() as tmp, patch(
            "skillweaver.execution.fast_path.codegen_do", new=AsyncMock(return_value=fake_asin_ok)
        ) as mock_do6:
            r6 = asyncio.run(
                fp.try_execute(
                    browser=None,  # type: ignore
                    lm=lm_asin,  # type: ignore
                    task_string="Buy item B09N9T673Q directly without selecting any options.",
                    knowledge_base=kb,
                    visible_functions=[fns["buy_product_with_options"]],
                    retrieval_trace={"candidates": [{"name": "buy_product_with_options", "rerank_prob": 0.95}]},
                    store_dir=tmp,
                )
            )
            self.assertTrue(r6.succeeded)
            self.assertFalse(r6.fallback_to_slow)
            self.assertTrue(r6.epistemic_gate["allowed"])
            mock_do6.assert_awaited_once()


class TestKVCacheContextAndPerfmon(unittest.TestCase):
    def test_prefix_byte_invariance_and_single_latest_screenshot(self):
        class DummyLM:
            def image_url_content_piece(self, img):
                return {"type": "image_url", "image_url": {"url": f"img://{img}"}}

        class DummyState:
            def __init__(self, idx: int):
                self.url = f"http://127.0.0.1:8000/page/{idx}"
                self.title = f"Page {idx}"
                self.screenshot = f"frame_{idx}"

            def get_axtree_string(self):
                return f"RootWebArea 'Page {self.title}'"

        lm = DummyLM()
        s0, s1, s2 = DummyState(0), DummyState(1), DummyState(2)
        act0 = {
            "step_by_step_reasoning": "go to orders",
            "python_code": "await page.goto('/orders')",
            "terminate_with_result": "",
            "result": {"output": None, "exception": None, "warnings": [], "stdout": "nav ok", "recovery_results": []},
        }
        act1 = {
            "step_by_step_reasoning": "click edit",
            "python_code": "await page.get_by_role('link').click()",
            "terminate_with_result": "",
            "result": {"output": {"ok": True}, "exception": None, "warnings": [], "stdout": "", "recovery_results": []},
        }

        m0 = build_kv_cache_friendly_messages(lm, [s0], [], "Ship order", [], "def ship(): ...", True, False)
        m1 = build_kv_cache_friendly_messages(lm, [s0, s1], [act0], "Ship order", [], "def ship(): ...", True, False)
        m2 = build_kv_cache_friendly_messages(lm, [s0, s1, s2], [act0, act1], "Ship order", [], "def ship(): ...", True, False)

        # Prefix [0, 1] is 100% byte-for-byte identical across steps 0, 1, 2!
        self.assertEqual(m0[0], m1[0])
        self.assertEqual(m1[0], m2[0])
        self.assertEqual(m0[1], m1[1])
        self.assertEqual(m1[1], m2[1])
        # Historical turn pair from Step 0 stays byte-for-byte identical in Step 2!
        self.assertEqual(m1[2], m2[2])
        self.assertEqual(m1[3], m2[3])

        # Only the single latest screenshot is present in m2
        img_pieces = [
            p
            for msg in m2
            if isinstance(msg.get("content"), list)
            for p in msg["content"]
            if isinstance(p, dict) and p.get("type") == "image_url"
        ]
        self.assertEqual(len(img_pieces), 1)
        self.assertEqual(img_pieces[0]["image_url"]["url"], "img://frame_2")

        # _prepare_messages keeps schema hint in system[0] so prefix stays cacheable
        p1 = _prepare_messages(m1, json_schema={"type": "object"}, use_json_object_fallback=True)
        p2 = _prepare_messages(m2, json_schema={"type": "object"}, use_json_object_fallback=True)
        self.assertEqual(p1[0], p2[0])
        self.assertEqual(p1[1], p2[1])

        mon = PerformanceMonitoring()
        mon.log_token_usage("codegen", "openai:deepseek-flash", 2000, 300, cached_tokens=1500)
        self.assertEqual(mon.as_dict()["token_usages"][0]["cached_tokens"], 1500)

    def test_kv_messages_omit_duplicate_action_and_deduplicate_stdout_result(self):
        class DummyLM:
            def image_url_content_piece(self, img):
                return {"type": "image_url", "image_url": {"url": f"img://{img}"}}

        class DummyState:
            def __init__(self, idx: int):
                self.url = f"http://127.0.0.1:8003/page/{idx}"
                self.title = f"Page {idx}"
                self.screenshot = f"frame_{idx}"

            def get_axtree_string(self):
                return f"RootWebArea 'Page {self.title}'"

        payload = {"bought": False, "screened": [{"asin": f"B0000{i}", "price": 10.0 + i} for i in range(5)]}

        # 1. print(res); return res -> stdout equals repr(output): keep <result>, drop duplicate <stdout>
        act_dup_repr = {
            "step_by_step_reasoning": "call skill once",
            "python_code": "res = await search(page)\nprint(res)\nreturn res",
            "terminate_with_result": "",
            "result": {
                "output": payload,
                "exception": None,
                "warnings": [],
                "stdout": f"{payload}\n",
                "recovery_results": [],
            },
        }
        # 2. print(json.dumps(res)); return res -> JSON-equivalent: keep <result>, drop duplicate <stdout>
        act_dup_json = {
            "step_by_step_reasoning": "print json",
            "python_code": "return res",
            "terminate_with_result": "",
            "result": {
                "output": payload,
                "exception": None,
                "warnings": [],
                "stdout": json.dumps(payload) + "\n",
                "recovery_results": [],
            },
        }
        # 3. Extra logs + embedded large repr(output) in stdout -> keep <stdout>, drop duplicate <result>
        act_embedded = {
            "step_by_step_reasoning": "log and print",
            "python_code": "return res",
            "terminate_with_result": "",
            "result": {
                "output": payload,
                "exception": None,
                "warnings": [],
                "stdout": f"DEBUG found 5 items\n{repr(payload)}\n",
                "recovery_results": [],
            },
        }
        # 4. Distinct stdout and output -> keep both
        act_distinct = {
            "step_by_step_reasoning": "distinct",
            "python_code": "return {'ok': True}",
            "terminate_with_result": "",
            "result": {
                "output": {"ok": True},
                "exception": None,
                "warnings": [],
                "stdout": "clicked search button\n",
                "recovery_results": [],
            },
        }

        s_dup = codegen_action_to_string(act_dup_repr, include_action=True)
        self.assertIn("<reasoning>", s_dup)
        self.assertIn("<code>", s_dup)
        self.assertNotIn("<stdout>", s_dup)
        self.assertIn("<result>", s_dup)

        s_json = codegen_action_to_string(act_dup_json, include_action=False)
        self.assertNotIn("<reasoning>", s_json)
        self.assertNotIn("<code>", s_json)
        self.assertNotIn("<stdout>", s_json)
        self.assertIn("<result>", s_json)

        s_emb = codegen_action_to_string(act_embedded, include_action=False)
        self.assertIn("<stdout>", s_emb)
        self.assertNotIn("<result>", s_emb)

        s_dist = codegen_action_to_string(act_distinct, include_action=False)
        self.assertIn("<stdout>", s_dist)
        self.assertIn("<result>", s_dist)

        # In build_kv_cache_friendly_messages, assistant has reasoning/code, user does NOT duplicate them
        msgs = build_kv_cache_friendly_messages(
            DummyLM(),
            [DummyState(0), DummyState(1)],
            [act_dup_repr],
            "Find almonds",
            [],
            "def search(): ...",
            True,
            False,
        )
        self.assertEqual(msgs[2]["role"], "assistant")
        self.assertIn("call skill once", msgs[2]["content"])
        self.assertEqual(msgs[3]["role"], "user")
        self.assertNotIn("<reasoning>", msgs[3]["content"])
        self.assertNotIn("<code>", msgs[3]["content"])
        self.assertNotIn("<stdout>", msgs[3]["content"])
        self.assertIn("<result>", msgs[3]["content"])

    def test_ingress_compaction_offload_and_epoch_observation_masking_kv_stability(self):
        class DummyLM:
            def image_url_content_piece(self, img):
                return {"type": "image_url", "image_url": {"url": f"img://{img}"}}

        class DummyState:
            def __init__(self, idx: int):
                self.url = f"http://127.0.0.1:8003/page/{idx}"
                self.title = f"Page {idx}"
                self.screenshot = f"frame_{idx}"

            def get_axtree_string(self):
                return f"RootWebArea 'Page {self.title}'"

        huge_dict = {
            "bought": False,
            "reason": "no_qualifying_item",
            "qualifying_count": 55,
            "screened": [
                {
                    "asin": f"B09ITEM{i:03d}",
                    "title": f"Long Product Title Number {i} " + ("X" * 120),
                    "price": 19.99 + i,
                    "reason": "missing_option",
                }
                for i in range(40)
            ],
        }
        raw_repr_len = len(repr(huge_dict))
        self.assertGreater(raw_repr_len, 8000)

        with tempfile.TemporaryDirectory() as tmp:
            res_small = {"stdout": "ok", "output": {"ok": True}, "warnings": [], "exception": None}
            self.assertIsNone(offload_large_action_result(res_small, tmp, step=0))

            res_big = {
                "stdout": f"{huge_dict}\n",
                "output": huge_dict,
                "warnings": [],
                "exception": None,
                "recovery_results": [],
            }
            offload = offload_large_action_result(res_big, tmp, step=0, max_obs_chars=2000)
            expected_abs = str(Path(tmp) / "000_full_output.json")
            self.assertEqual(offload, expected_abs)
            self.assertEqual(res_big["offload_path"], expected_abs)
            self.assertTrue(Path(offload).is_absolute())
            self.assertTrue(Path(offload).exists())
            with open(offload, "r", encoding="utf-8") as f:
                loaded_payload = json.load(f)
            self.assertEqual(loaded_payload["step"], 0)
            self.assertEqual(loaded_payload["output"]["reason"], "no_qualifying_item")

            compacted = compact_output_for_prompt(huge_dict, max_chars=2000, offload_path=offload)
            self.assertLessEqual(len(compacted), 2050)
            self.assertIn("'bought': False", compacted)
            self.assertIn("'reason': 'no_qualifying_item'", compacted)
            self.assertIn("+35 more items omitted", compacted)
            self.assertIn("000_full_output.json", compacted)
            self.assertIn("JSON keys: step, output, stdout; use data['output']", compacted)

        # Verify staircase Epoch Observation Masking preserves KV-Cache inside every 3-step epoch
        self.assertEqual(compute_epoch_mask_cutoff([1800, 1800, 1800, 1800], high_watermark_chars=8000), 0)
        self.assertEqual(compute_epoch_mask_cutoff([1800] * 5, high_watermark_chars=8000, epoch_stride=3, keep_recent=2), 3)
        self.assertEqual(compute_epoch_mask_cutoff([1800] * 6, high_watermark_chars=8000, epoch_stride=3, keep_recent=2), 3)
        self.assertEqual(compute_epoch_mask_cutoff([1800] * 7, high_watermark_chars=8000, epoch_stride=3, keep_recent=2), 3)
        self.assertEqual(compute_epoch_mask_cutoff([1800] * 8, high_watermark_chars=8000, epoch_stride=3, keep_recent=2), 6)

        lm = DummyLM()
        states = [DummyState(i) for i in range(9)]
        actions = [
            {
                "step_by_step_reasoning": f"step {i} search",
                "python_code": f"res = await search_{i}(page)",
                "terminate_with_result": "",
                "result": {
                    "stdout": ("HEAD_" + ("A" * 2500) + "_TAIL") if i % 2 == 1 else "",
                    "output": huge_dict if i % 2 == 0 else "ok",
                    "offload_path": f"{i:03d}_full_output.json",
                    "exception": None,
                    "warnings": [],
                    "recovery_results": [],
                },
            }
            for i in range(8)
        ]

        m5 = build_kv_cache_friendly_messages(lm, states[:6], actions[:5], "Buy pumps", [], "def s(): ...", True, False)
        m6 = build_kv_cache_friendly_messages(lm, states[:7], actions[:6], "Buy pumps", [], "def s(): ...", True, False)
        m7 = build_kv_cache_friendly_messages(lm, states[:8], actions[:7], "Buy pumps", [], "def s(): ...", True, False)
        m8 = build_kv_cache_friendly_messages(lm, states[:9], actions[:8], "Buy pumps", [], "def s(): ...", True, False)

        # At Step 5: Steps 0, 1, 2 are masked; Steps 3, 4 stay full compacted
        for step_idx in (0, 1, 2):
            user_msg = m5[2 + step_idx * 2 + 1]["content"]
            self.assertIn(f"[Step {step_idx} Observation Masked]", user_msg)
            self.assertIn(f"full_payload={step_idx:03d}_full_output.json", user_msg)
        self.assertIn("[Step 3 Execution Result]", m5[2 + 3 * 2 + 1]["content"])
        self.assertIn("[Step 4 Execution Result]", m5[2 + 4 * 2 + 1]["content"])

        # Within the same epoch (Steps 5 -> 6 -> 7), all existing prefix messages stay 100% byte-identical!
        self.assertEqual(m5[:-1], m6[: len(m5) - 1])
        self.assertEqual(m6[:-1], m7[: len(m6) - 1])

        # Across epoch boundary (Steps 7 -> 8), Steps 0..2 remain byte-identical, while Steps 3..5 fold in one batch
        self.assertEqual(m7[: 2 + 3 * 2], m8[: 2 + 3 * 2])
        self.assertIn("[Step 5 Observation Masked]", m8[2 + 5 * 2 + 1]["content"])
        self.assertIn("[Step 6 Execution Result]", m8[2 + 6 * 2 + 1]["content"])
        self.assertIn("[Step 7 Execution Result]", m8[2 + 7 * 2 + 1]["content"])


class TestLegacyWebToMCPGateway(unittest.TestCase):
    def test_mcp_jsonrpc_lifecycle_isolation_safety_and_transparent_self_heal(self):
        store = VersionedSkillStore()
        sv_ship = store.submit_draft("ship_order_with_tracking", SAMPLE_SHIP_SKILL, reference="iter_0")
        store.promote("ship_order_with_tracking", sv_ship.version, reference="iter_0:gate")

        sv_tkt = store.submit_draft("update_after_sales_ticket", SAMPLE_TICKET_SKILL, reference="iter_1")
        store.promote("update_after_sales_ticket", sv_tkt.version, reference="iter_1:gate")

        # Unverified draft must NEVER leak to MCP tools/list!
        store.submit_draft("unverified_draft_skill", SAMPLE_PRODUCT_SKILL, reference="iter_2")

        ship_lines = SAMPLE_SHIP_SKILL.splitlines()
        offset = next(i for i, l in enumerate(ship_lines) if "Update Order" in l)

        async def mock_executor(name: str, args: dict):
            return {
                "output": {"shipped": args["order_number"], "tracking": args["tracking_number"]},
                "exception": None,
                "warnings": [],
                "stdout": "",
                "recovery_results": [
                    {
                        "action_name": "click",
                        "outcome": "success",
                        "attempts": [
                            {
                                "choice": "B",
                                "locator_code": 'page.get_by_role("button", name="Save Order Changes")',
                                "error": "",
                            }
                        ],
                        "debug": {
                            "error_function_name": "ship_order_with_tracking",
                            "error_function_offset_line": offset,
                            "error_function_source": SAMPLE_SHIP_SKILL,
                        },
                    }
                ],
            }

        with tempfile.TemporaryDirectory() as tmp:
            gw = SkillWeaverMCPGateway(
                store=store,
                store_dir=tmp,
                safety_policy="strict",
                enable_self_heal=True,
                executor=mock_executor,
            )
            app = create_mcp_http_app(gw)
            client = TestClient(app)

            # 1. Initialize handshake
            r_init = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(r_init.status_code, 200)
            self.assertEqual(r_init.json()["result"]["serverInfo"]["name"], "skillweaver-legacy-web-mcp")

            # 2. tools/list exposes ONLY Verified skills (2 tools, NOT unverified_draft_skill)
            r_list = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools = r_list.json()["result"]["tools"]
            tool_names = [t["name"] for t in tools]
            self.assertEqual(tool_names, ["ship_order_with_tracking", "update_after_sales_ticket"])
            self.assertNotIn("unverified_draft_skill", tool_names)

            # 3. tools/call rejects invalid args via Pydantic
            r_bad = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "ship_order_with_tracking", "arguments": {"order_number": ""}},
                },
            )
            self.assertTrue(r_bad.json()["result"]["isError"])

            # 4. tools/call blocks high-risk refund under strict policy
            r_block = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "update_after_sales_ticket",
                        "arguments": {
                            "ticket_number": "TKT-501",
                            "assignee": "ops_kai",
                            "status": "resolved",
                            "refund_linked_order": True,
                        },
                    },
                },
            )
            self.assertTrue(r_block.json()["result"]["isError"])
            self.assertIn("SafetyGate", r_block.json()["result"]["content"][0]["text"])

            # 5. tools/call succeeds AND transparently AST-hotfixes v1 -> v2 Verified!
            r_ok = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "ship_order_with_tracking",
                        "arguments": {"order_number": "ORD-2026-001", "tracking_number": "SF999001"},
                    },
                },
            )
            res_body = r_ok.json()["result"]
            self.assertFalse(res_body["isError"])
            payload = json.loads(res_body["content"][0]["text"])
            self.assertTrue(payload["self_healed"])
            self.assertEqual(payload["skill_version"], 2)

            # Subsequent tools/list immediately reflects upgraded v2!
            r_list2 = client.post("/mcp", json={"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {}})
            ship_tool = next(t for t in r_list2.json()["result"]["tools"] if t["name"] == "ship_order_with_tracking")
            self.assertIn("v2", ship_tool["description"])

    def test_dashboard_mcp_tools_endpoint_on_real_v4_store(self):
        v4_reg = Path(__file__).resolve().parent.parent / "logs" / "explore_mock_ops_v4" / "skill_store" / "registry.json"
        if not v4_reg.exists():
            self.skipTest("explore_mock_ops_v4 not present")
        from dashboard.app import app as dash_app

        client = TestClient(dash_app)
        r = client.get("/api/mcp/tools", params={"run_name": "explore_mock_ops_v4"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Unsupported skill registry format", r.json()["detail"])


if __name__ == "__main__":
    unittest.main()
