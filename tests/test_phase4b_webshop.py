"""Phase 4B 单元测试与集成测试（公认高难基准 WebShop）：
1. 官方 NeurIPS 2022 WebShop 多维连续奖励公式（全中 / 漏规格 / 超预算 / 买错品类）；
2. 全部 60 条任务（36 train / 24 test）Oracle 100% 可解性硬校验；
3. FastAPI HTML SSR WebShop 服务完整购物闭环（搜索 -> 分页 -> 详情页签 -> 选规格 -> Buy Now -> 拿满分）；
4. 高吞吐纯内存 WebShopTextEnv（供 Phase 5 Agentic RL 并发采样）多轮交互与非法动作兜底。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks.webshop_data import load_webshop_dataset
from benchmarks.webshop_env import WebShopEngine, WebShopTextEnv
from benchmarks.webshop_reward import compute_webshop_reward


class TestWebShopRewardFormula(unittest.TestCase):
    def setUp(self):
        self.product = {
            "asin": "B0WS99999",
            "title": "StridePro Running Shoes - Waterproof, Breathable Mesh",
            "category": "fashion",
            "product_category": "running shoes",
            "price": 68.0,
            "attributes": ["waterproof", "breathable mesh", "arch support"],
            "bullet_points": ["Lightweight design with arch support."],
            "description": "Official running shoes.",
            "options": {"color": ["black", "navy blue"], "size": ["9", "10"]},
        }
        self.goal = {
            "category": "fashion",
            "product_category": "running shoes",
            "query": "running shoes",
            "attributes": ["waterproof", "breathable mesh", "arch support"],
            "goal_options": {"color": "navy blue", "size": "10"},
            "price_upper": 75.0,
        }

    def test_exact_match_gets_full_reward(self):
        rb = compute_webshop_reward(self.product, {"color": "navy blue", "size": "10"}, self.goal)
        self.assertEqual(rb.reward, 1.0)
        self.assertTrue(rb.success)
        self.assertEqual(rb.r_type, 1.0)
        self.assertEqual(rb.r_att, 1.0)
        self.assertEqual(rb.r_opt, 1.0)
        self.assertEqual(rb.r_price, 1.0)

    def test_missing_option_and_over_budget_penalties(self):
        # Missing size option: 3 atts + 1 opt + 1 price = 5 / 6
        rb_opt = compute_webshop_reward(self.product, {"color": "navy blue"}, self.goal)
        self.assertAlmostEqual(rb_opt.reward, 5 / 6, places=3)
        self.assertFalse(rb_opt.success)
        self.assertIn("size", rb_opt.missed_options)

        # Over budget: price_upper = 60.0 -> r_price = 0.0 -> 5 / 6
        tight_goal = {**self.goal, "price_upper": 60.0}
        rb_price = compute_webshop_reward(self.product, {"color": "navy blue", "size": "10"}, tight_goal)
        self.assertEqual(rb_price.r_price, 0.0)
        self.assertAlmostEqual(rb_price.reward, 5 / 6, places=3)
        self.assertFalse(rb_price.success)

    def test_wrong_category_heavy_penalty(self):
        wrong_prod = {
            "asin": "B0WS88888",
            "title": "SoundPulse Wireless Earbuds",
            "category": "electronics",
            "product_category": "wireless earbuds",
            "price": 35.0,
            "attributes": ["usb c charging"],
            "bullet_points": [],
            "description": "",
            "options": {"color": ["black"]},
        }
        rb = compute_webshop_reward(wrong_prod, {"color": "black"}, self.goal)
        self.assertEqual(rb.r_type, 0.1)
        self.assertLessEqual(rb.reward, 0.1)
        self.assertFalse(rb.success)


class TestWebShopDatasetAndServer(unittest.TestCase):
    def test_all_tasks_have_oracle_solvable_reference(self):
        products, goals, source = load_webshop_dataset()
        self.assertGreaterEqual(len(products), 100)
        self.assertGreaterEqual(len(goals), 50)
        by_asin = {p["asin"]: p for p in products}
        train_cnt = sum(1 for g in goals if g["split"] == "train")
        test_cnt = sum(1 for g in goals if g["split"] == "test")
        self.assertGreater(train_cnt, 0)
        self.assertGreater(test_cnt, 0)

        for g in goals:
            ref_prod = by_asin[g["reference_asin"]]
            rb = compute_webshop_reward(ref_prod, g["goal_options"], g)
            self.assertTrue(
                rb.success,
                f"Task {g['task_id']} oracle reference {g['reference_asin']} did not score 1.0: {rb}",
            )

    def test_webshop_fastapi_server_full_purchase_flow(self):
        from benchmarks.webshop_server import app as ws_app

        client = TestClient(ws_app)
        tasks_r = client.get("/__webshop/tasks", params={"split": "test"})
        self.assertEqual(tasks_r.status_code, 200)
        goal = tasks_r.json()["tasks"][0]
        tid = goal["task_id"]
        ref_asin = goal["reference_asin"]

        # 1. Reset session to target test task
        self.assertEqual(client.post("/__webshop/session/reset", params={"task_id": tid}).status_code, 200)
        home = client.get("/")
        self.assertIn(goal["instruction_text"][:30], home.text)

        # 2. Search returns paginated results
        sr = client.get("/search_results", params={"q": goal["query"], "page": 1})
        self.assertEqual(sr.status_code, 200)
        self.assertIn("Page 1 of", sr.text)

        # 3. Inspect item detail & Features tab
        item_r = client.get(f"/item/{ref_asin}", params={"tab": "features"})
        self.assertEqual(item_r.status_code, 200)
        self.assertIn("Features", item_r.text)
        self.assertIn("Buy Now", item_r.text)

        # 4. Select all required options
        for ok, ov in goal["goal_options"].items():
            sel_r = client.post(
                f"/item/{ref_asin}/select",
                data={"opt_key": ok, "opt_val": ov, "q": goal["query"], "page": "1", "tab": "overview"},
                follow_redirects=False,
            )
            self.assertEqual(sel_r.status_code, 303)

        # 5. Buy Now -> Verify reward == 1.0 via Hard Verifier endpoint
        buy_r = client.post(f"/item/{ref_asin}/buy", follow_redirects=True)
        self.assertEqual(buy_r.status_code, 200)
        self.assertIn("Thank you for shopping", buy_r.text)

        st = client.get("/__webshop/session/state").json()
        self.assertEqual(st["purchased_asin"], ref_asin)
        self.assertEqual(st["reward_breakdown"]["reward"], 1.0)
        self.assertTrue(st["reward_breakdown"]["success"])

    def test_webshop_text_env_multi_turn_rl_loop(self):
        engine = WebShopEngine()
        env = WebShopTextEnv(engine=engine, max_steps=12)
        test_goal = engine.get_tasks("test")[1]

        obs, info = env.reset(task_id=test_goal["task_id"])
        self.assertIn("Search Home", obs)

        # Invalid action safely flagged without crashing
        obs_inv, rew_inv, done_inv, info_inv = env.step("nonsense action")
        self.assertTrue(info_inv.get("invalid_action"))
        self.assertEqual(rew_inv, 0.0)
        self.assertFalse(done_inv)

        # Search -> Click target ASIN -> Features -> Select options -> Buy Now
        obs, rew, done, _ = env.step(f"search[{test_goal['query']}]")
        self.assertIn("Search Results", obs)
        self.assertFalse(done)

        obs, rew, done, _ = env.step(f"click[{test_goal['reference_asin']}]")
        self.assertIn("Product Detail", obs)

        obs, rew, done, _ = env.step("click[features]")
        self.assertIn("Features:", obs)

        for _, ov in test_goal["goal_options"].items():
            obs, rew, done, _ = env.step(f"click[{ov}]")
            self.assertFalse(done)

        obs, rew, done, info_end = env.step("click[buy now]")
        self.assertTrue(done)
        self.assertEqual(rew, 1.0)
        self.assertTrue(info_end["success"])


class TestWebShopExploreFixes(unittest.TestCase):
    def test_generate_schema_and_coerce_llm_stringified_args(self):
        import ast
        from skillweaver.knowledge_base.generate_schema import (
            coerce_arguments_to_function_ast,
            generate_schema,
        )

        src = '''
async def search_and_buy(page, query, max_pages=3, max_price=65.0, include_features=False, option_values=None, required_options=None):
    return {}
'''
        fn = ast.parse(src).body[0]
        schema = generate_schema(fn)
        self.assertEqual(schema["max_pages"]["type"], "integer")
        self.assertEqual(schema["max_price"]["type"], "number")
        self.assertEqual(schema["include_features"]["type"], "boolean")
        self.assertEqual(schema["option_values"]["type"], "array")
        self.assertEqual(schema["required_options"]["type"], "array")

        coerced = coerce_arguments_to_function_ast(
            fn,
            {
                "query": "running shoes",
                "max_pages": "3",
                "max_price": "$65.50",
                "include_features": "False",
                "option_values": '["black", "8"]',
                "required_options": "crimson red, 9",
            },
        )
        self.assertEqual(coerced["max_pages"], 3)
        self.assertIsInstance(coerced["max_pages"], int)
        self.assertAlmostEqual(coerced["max_price"], 65.5)
        self.assertIs(coerced["include_features"], False)
        self.assertEqual(coerced["option_values"], ["black", "8"])
        self.assertEqual(coerced["required_options"], ["crimson red", "9"])

    def test_replay_gate_rejects_explicit_failure_receipt(self):
        import asyncio
        from skillweaver.evolution.replay_gate import ReplayCase, ReplayGate
        from skillweaver.evolution.versioned_store import VersionedSkillStore

        store = VersionedSkillStore()
        src = '''
async def buy_item(page, product_code: str):
    """Buy item."""
    await page.goto(f"/item/{product_code}")
    return {"success": False, "reason": "missing options"}
'''
        sv = store.submit_draft("buy_item", src, reference="iter_1")

        async def mock_exec(mod_src, fn_name, kwargs):
            return {"output": {"success": False, "reason": "missing options"}, "exception": None, "recovery_count": 0}

        gate = ReplayGate(require_non_empty_receipt=True, run_type_check=False)
        rep = asyncio.run(
            gate.evaluate_and_apply(store, "buy_item", sv.version, [ReplayCase("c1", {"product_code": "B0WS01001"})], mock_exec)
        )
        self.assertFalse(rep.passed)
        self.assertIn("failure receipt", rep.reason.lower())
        self.assertIsNone(store.get_active_verified("buy_item"))

    def test_site_probe_normalizes_webshop_asins_but_keeps_words(self):
        from skillweaver.exploration.site_probe import normalize_path_pattern

        self.assertEqual(normalize_path_pattern("/item/B0WS01001"), "/item/<id>")
        self.assertEqual(normalize_path_pattern("/item/B07H8QMZWV"), "/item/<id>")
        self.assertEqual(normalize_path_pattern("/orders/ORD-2026-001"), "/orders/<id>")
        self.assertEqual(normalize_path_pattern("/search_results"), "/search_results")
        self.assertEqual(normalize_path_pattern("/DASHBOARD"), "/DASHBOARD")


class TestWebShopP0HardeningFixes(unittest.TestCase):
    def test_parse_human_goal_options_respects_instruction_options_and_no_overwrite(self):
        from benchmarks.webshop_data import _parse_human_goal_options

        # 复现 ws_p1k_0309 (B09HX5CD2D)：options 含多个同 key 候选项，不应被最后一项覆盖
        prod_opts_shorts = {
            "color": ["Heather Charcoal", "Heather Grey"],
            "size": ["Small", "Medium", "Large"],
        }
        entry_shorts = {
            "options": [
                "color: heather charcoal",
                "color: heather grey",
                "size: small",
                "size: medium",
                "size: large",
            ],
            "instruction_options": ["heather charcoal", "small"],
        }
        self.assertEqual(
            _parse_human_goal_options(entry_shorts, prod_opts_shorts),
            {"color": "Heather Charcoal", "size": "Small"},
        )

        # 复现 ws_p1k_0308 (B099231V35)：题干只提 orange 未提尺码，不应塞入 size=Small
        prod_opts_pants = {"color": ["Orange", "Black"], "size": ["Small", "Medium"]}
        entry_pants = {
            "options": ["color: orange", "size: small"],
            "instruction_options": ["orange"],
        }
        self.assertEqual(
            _parse_human_goal_options(entry_pants, prod_opts_pants),
            {"color": "Orange"},
        )

        # 复现 ws_p1k_0302 (B003I567W4)：instruction_options 仅含 pecan，不应混入默认 Pack of 1
        prod_opts_almonds = {
            "flavor name": ["Pecan", "Honey Roasted"],
            "size": ["4.25 Ounce (Pack of 1)", "4.25 Ounce (Pack of 12)"],
        }
        entry_almonds = {
            "options": ["flavor name: pecan", "size: 4.25 ounce (pack of 1)"],
            "instruction_options": ["pecan"],
        }
        self.assertEqual(
            _parse_human_goal_options(entry_almonds, prod_opts_almonds),
            {"flavor name": "Pecan"},
        )

        # 验证已拉取的 Princeton 1,000 官方真实任务集已全部正确对齐
        _, goals, source = load_webshop_dataset()
        if "official_princeton" in source:
            by_ref = {g["reference_asin"]: g for g in goals if g.get("is_human_instruction")}
            if "B09HX5CD2D" in by_ref:
                self.assertEqual(
                    {k: v.lower() for k, v in by_ref["B09HX5CD2D"]["goal_options"].items()},
                    {"color": "heather charcoal", "size": "small"},
                )
            if "B099231V35" in by_ref:
                self.assertNotIn("size", by_ref["B099231V35"]["goal_options"])
            if "B003I567W4" in by_ref:
                self.assertNotIn("size", by_ref["B003I567W4"]["goal_options"])

    def test_terminal_url_matcher_and_attempt_task_early_stop(self):
        import asyncio
        import tempfile
        from unittest.mock import AsyncMock, patch

        from skillweaver.attempt_task import _matches_terminal_url, attempt_task
        from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

        self.assertEqual(_matches_terminal_url("/done", ["/done"]), "/done")
        self.assertEqual(_matches_terminal_url("/done?order=42", ["/done"]), "/done")
        self.assertEqual(_matches_terminal_url("/done/receipt", ["/done"]), "/done")
        self.assertEqual(_matches_terminal_url("/checkout/ok", ["^/checkout/ok$"]), "^/checkout/ok$")
        self.assertIsNone(_matches_terminal_url("/item/B001", ["/done"]))
        self.assertIsNone(_matches_terminal_url("/search_results?q=done", ["/done"]))

        class _FakeState:
            def __init__(self, rel_url: str):
                self.relative_url = rel_url
                self.url = f"http://127.0.0.1:8003{rel_url}"

            def save(self, store_dir: str, prefix: str):
                pass

            def get_axtree_string(self):
                return f"URL: {self.relative_url}"

        class _FakePage:
            async def wait_for_load_state(self, *args, **kwargs):
                pass

        class _FakeBrowser:
            def __init__(self):
                self.active_page = _FakePage()
                self._obs = [_FakeState("/item/B001"), _FakeState("/done")]
                self._idx = 0

            async def observe(self):
                st = self._obs[min(self._idx, len(self._obs) - 1)]
                self._idx += 1
                return st

        gen_mock = AsyncMock(
            return_value={
                "step_by_step_reasoning": "Click Buy Now",
                "python_code": "async def act(page):\n    await page.get_by_role('button', name='Buy Now').click()",
                "terminate_with_result": "",
            }
        )
        do_mock = AsyncMock(
            return_value={
                "output": None,
                "exception": None,
                "warnings": [],
                "stdout": "",
                "recovery_results": [],
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("skillweaver.attempt_task.codegen_generate", gen_mock), patch(
                "skillweaver.attempt_task.codegen_do", do_mock
            ), patch(
                "skillweaver.attempt_task.create_skill_library_prompt",
                AsyncMock(return_value=([], "", "")),
            ), patch(
                "skillweaver.attempt_task.codegen_trajectory_to_string",
                return_value="ok",
            ):
                states, actions = asyncio.run(
                    attempt_task(
                        browser=_FakeBrowser(),  # type: ignore[arg-type]
                        lm=None,  # type: ignore[arg-type]
                        task={"type": "prod", "task": "Buy item"},
                        max_steps=5,
                        knowledge_base=KnowledgeBase(),
                        store_dir=tmpdir,
                        terminal_url_patterns=["/done"],
                    )
                )
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(states), 2)
        self.assertEqual(gen_mock.await_count, 1)
        self.assertEqual(actions[0]["terminal_url_early_stop"]["relative_url"], "/done")

    def test_fix_code_formatting_and_ast_precheck_prevent_syntax_corruptions(self):
        import ast
        import asyncio
        import tempfile

        from skillweaver.agent import codegen_do, validate_act_code_ast
        from skillweaver.attempt_task import fix_code_formatting
        from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

        # 1. 复现 ws_p1k_0302 / 0311：多行代码含 `txt.split("\n")` 且在 for 循环里做 await 赋值
        tricky_code = '''async def act(page):
    for p in [1, 3, 4, 5]:
        await page.goto(f"http://127.0.0.1:8003/search_results?q=blue&page={p}")
        txt = await page.get_by_role("main").inner_text()
        lines = txt.split("\\n")
        for ln in lines:
            if "blue" in ln.lower():
                print(ln)'''
        formatted = fix_code_formatting(tricky_code)
        ast.parse(formatted)  # 不得抛出 SyntaxError / IndentationError
        self.assertIn('txt.split("\\n")', formatted)
        self.assertNotIn("return txt", formatted)
        ok, _, err = validate_act_code_ast(formatted)
        self.assertTrue(ok, f"Expected valid AST, got: {err}")

        # 2. 顶层 `res = await ...` 无 return 时仍应安全在顶层缩进补 `return res`
        top_level_code = "async def act(page):\n    res = await search_items(page, 'shoes')"
        formatted_top = fix_code_formatting(top_level_code)
        ast.parse(formatted_top)
        self.assertTrue(formatted_top.rstrip().endswith("    return res"))

        # 3. 单行双重转义代码与 markdown 围栏代码仍可正常还原
        escaped_single = "```python\nasync def act(page):\\n    res = await foo(page)\n```"
        formatted_esc = fix_code_formatting(escaped_single)
        ast.parse(formatted_esc)
        self.assertIn("return res", formatted_esc)

        # 4. 真正语法损坏的代码在 codegen_do 动态 import 前即被 AST 预检拦截，零副作用
        bad_code = "async def act(page):\n    if True\n        pass"
        ok_bad, exc_bad, msg_bad = validate_act_code_ast(bad_code)
        self.assertFalse(ok_bad)
        self.assertIsInstance(exc_bad, SyntaxError)
        self.assertIn("SyntaxError", msg_bad or "")

        class _DummyBrowser:
            active_page = None

        with tempfile.TemporaryDirectory() as tmpdir:
            out = asyncio.run(
                codegen_do(
                    browser=_DummyBrowser(),  # type: ignore[arg-type]
                    knowledge_base=KnowledgeBase(),
                    code=bad_code,
                    filename=f"{tmpdir}/py_bad.py",
                    disabled_function_names=[],
                    allow_recovery=False,
                )
            )
        self.assertIsNotNone(out["exception"])
        self.assertEqual(out["exception"]["type"], "SyntaxError")
        self.assertFalse(Path(f"{tmpdir}/py_bad.py").exists())

    def test_load_parent_versioned_store_inherits_versions_and_regression_cases(self):
        import tempfile
        from skillweaver.evolution.versioned_store import VersionedSkillStore
        from skillweaver.explore import load_parent_versioned_store

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = VersionedSkillStore()
            sv = store.submit_draft(
                "search_products",
                "async def search_products(page, query: str):\n    return [query]\n",
                reference="iter_0",
            )
            store.promote(
                "search_products",
                sv.version,
                reference="iter_0:replay_gate",
                regression_args={"query": "running shoes"},
            )
            store.save(root / "skill_store")

            # 模拟标准目录结构 `<run>/iter_7/kb_post`
            kb_prefix = root / "iter_7" / "kb_post"
            kb_prefix.parent.mkdir(parents=True, exist_ok=True)
            inherited = load_parent_versioned_store(str(kb_prefix))
            self.assertIsNotNone(inherited)
            assert inherited is not None
            rec = inherited.records["search_products"]
            self.assertEqual(rec.active_version, 1)
            self.assertEqual(rec.regression_cases, [{"query": "running shoes"}])
            # 升级到 v2 不影响父目录落盘文件
            sv2 = inherited.submit_draft(
                "search_products",
                "async def search_products(page, query: str):\n    return [query, 'v2']\n",
                reference="iter_0_warm",
            )
            self.assertEqual(sv2.version, 2)
            parent_reloaded = VersionedSkillStore.load(root / "skill_store")
            self.assertEqual(len(parent_reloaded.records["search_products"].versions), 1)


if __name__ == "__main__":
    unittest.main()
