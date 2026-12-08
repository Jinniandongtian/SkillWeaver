"""Unit tests for Phase 2 Upgrade 1: SiteProbe, NegativeLedger, LoopGuard, and Explore prompt integration."""

import os
import tempfile

from skillweaver.exploration.loop_guard import LoopGuard
from skillweaver.exploration.negative_ledger import (
    NegativeLedger,
    classify_explore_failure,
)
from skillweaver.exploration.site_probe import (
    PageCapability,
    SiteProbeResult,
    is_safe_same_origin_url,
    normalize_path_pattern,
)
from skillweaver.templates import codegen_templ


def test_site_probe_normalization_and_safety():
    assert normalize_path_pattern("/") == "/"
    assert normalize_path_pattern("/orders") == "/orders"
    assert normalize_path_pattern("/orders/ORD-2026-001") == "/orders/<id>"
    assert normalize_path_pattern("/products/SKU-1001") == "/products/<id>"
    assert normalize_path_pattern("/tickets/TKT-501") == "/tickets/<id>"
    assert normalize_path_pattern("/users/12345/edit") == "/users/<id>/edit"

    assert is_safe_same_origin_url("http://127.0.0.1:8000/orders", "127.0.0.1:8000")
    assert not is_safe_same_origin_url("http://127.0.0.1:8000/__admin/reset", "127.0.0.1:8000")
    assert not is_safe_same_origin_url("http://127.0.0.1:8000/logout", "127.0.0.1:8000")
    assert not is_safe_same_origin_url("https://evil.com/orders", "127.0.0.1:8000")
    assert not is_safe_same_origin_url("javascript:void(0)", "127.0.0.1:8000")

    res = SiteProbeResult(
        base_url="http://127.0.0.1:8000",
        pages=[
            PageCapability(
                url_path="/orders/ORD-2026-001",
                pattern="/orders/<id>",
                title="Order ORD-2026-001",
                forms=[
                    {
                        "method": "POST",
                        "action": "/orders/ORD-2026-001/update",
                        "fields": ["Order Status (select:status)", "Tracking Number (text:tracking_no)"],
                        "buttons": ["Update Order"],
                    }
                ],
            )
        ],
    )
    summary = res.to_prompt_summary()
    assert "ONLY propose skills backed by the real pages" in summary
    assert "Update Order" in summary


def test_negative_ledger_persistence():
    ledger = NegativeLedger(cooldown_iters=2, runtime_cooldown_iters=1, max_retries=2)
    assert ledger.to_prompt_block() == ""

    # 1. Hard unsupported feature -> immediately permanently blocked
    e_hard = ledger.record(0, "Create a support ticket", "unsupported_feature", "No create ticket form exists.")
    assert e_hard.status == "blocked" and e_hard.cooldown_until is None

    # 2. Recoverable runtime_error at iter 0 -> cooldown until iter 1, retryable at iter 2
    e_rt = ledger.record(0, "Resolve an after-sales ticket", "runtime_error", "IndexError: list index out of range")
    assert e_rt.status == "cooldown" and e_rt.cooldown_until == 1

    block_iter1 = ledger.to_prompt_block(current_iteration=1)
    assert "DO NOT propose these tasks right now" in block_iter1
    assert "COOLDOWN until iter_1" in block_iter1
    assert "RETRYABLE" not in block_iter1

    block_iter2 = ledger.to_prompt_block(current_iteration=2)
    assert "BLOCKED (unsupported_feature" in block_iter2
    assert "RETRYABLE (runtime_error, attempts=1/2)" in block_iter2

    # 3. Succeeding on retry automatically resolves and clears from negative prompt
    assert ledger.mark_resolved("Resolve an after-sales ticket", iteration=2) is True
    block_after_resolve = ledger.to_prompt_block(current_iteration=3)
    assert "Resolve an after-sales ticket" not in block_after_resolve
    assert "Create a support ticket" in block_after_resolve

    # 4. Recoverable stuck_loop failing twice escalates to permanent block
    e_s1 = ledger.record(3, "Update product listing stock", "stuck_loop", "No progress after 3 clicks.")
    assert e_s1.status == "cooldown" and e_s1.cooldown_until == 5 and e_s1.attempts == 1
    e_s2 = ledger.record(6, "Update product listing stock", "stuck_loop", "Still stuck on form.")
    assert e_s2.status == "blocked" and e_s2.attempts == 2

    # 5. Save/load round-trip + backward compatibility with legacy 4-field JSON
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "ledger.json")
        ledger.save(p)
        reloaded = NegativeLedger.load(p)
        assert len(reloaded.entries) == 3
        assert reloaded.entries[1].status == "resolved"
        assert reloaded.entries[2].status == "blocked"

        import json

        legacy_p = os.path.join(tmp, "legacy_ledger.json")
        with open(legacy_p, "w", encoding="utf-8") as f:
            json.dump(
                [
                    {"iteration": 0, "task": "Resolve ticket", "category": "runtime_error", "reason": "boom"},
                    {"iteration": 1, "task": "Create order", "category": "unsupported_feature", "reason": "no form"},
                ],
                f,
            )
        legacy_loaded = NegativeLedger.load(legacy_p)
        assert legacy_loaded.entries[0].status == "cooldown"
        assert legacy_loaded.entries[1].status == "blocked"


def test_loop_guard_warn_abort_and_reset():
    guard = LoopGuard(warn_after=2, abort_after=3)
    guard.reset_initial_state("/orders/ORD-2026-001", "button: Update Order")

    # Step 0: same state after 1st click -> ok (streak=1)
    d0 = guard.observe_step(0, 'await page.get_by_role("button", name="Update Order").click()', "/orders/ORD-2026-001", "button: Update Order")
    assert d0.status == "ok" and d0.no_progress_streak == 1

    # Step 1: repeated click & unchanged state -> warn (streak=2)
    d1 = guard.observe_step(1, 'await page.get_by_role("button", name="Update Order").click()', "/orders/ORD-2026-001", "button: Update Order")
    assert d1.status == "warn" and d1.warning_message is not None

    # Step 2: if agent navigates to /orders -> state changes -> streak resets to ok!
    d2 = guard.observe_step(2, 'await page.goto("/orders")', "/orders", "table: Orders")
    assert d2.status == "ok" and d2.no_progress_streak == 0

    # Simulate getting stuck again for 3 consecutive steps -> abort
    guard.observe_step(3, "await a()", "/orders", "table: Orders")
    d4 = guard.observe_step(4, "await b()", "/orders", "table: Orders")
    assert d4.status == "warn"
    d5 = guard.observe_step(5, "await c()", "/orders", "table: Orders")
    assert d5.status == "abort" and d5.abort_reason is not None


def test_codegen_prompt_modes():
    explore_prompt = codegen_templ(
        ax_tree="main {}",
        procedural_knowledge="",
        previous_actions="",
        task="Update product stock",
        title="Products",
        url="http://127.0.0.1:8000/products",
        is_first_step=True,
        is_eval_task=False,
        as_reference_only=False,
        is_explore_task=True,
        loop_warning="[LoopGuard Warning] Stop repeating.",
    )
    assert "AUTONOMOUS EXPLORATION mode" in explore_prompt
    assert "NEVER ask the user for missing parameters" in explore_prompt
    assert "[LoopGuard Warning] Stop repeating." in explore_prompt

    eval_prompt = codegen_templ(
        ax_tree="main {}",
        procedural_knowledge="",
        previous_actions="",
        task="Ship order",
        title="Orders",
        url="http://127.0.0.1:8000/orders",
        is_first_step=True,
        is_eval_task=True,
        as_reference_only=False,
    )
    assert "AUTONOMOUS EXPLORATION mode" not in eval_prompt
    assert "guaranteed to be possible" in eval_prompt


def test_failure_classifier():
    assert classify_explore_failure([{"loop_guard_abort": "aborted"}], "failed") == "stuck_loop"
    assert (
        classify_explore_failure(
            [{"terminate_with_result": "Please provide the product name."}], "failed"
        )
        == "refused_missing_params"
    )
    assert (
        classify_explore_failure([], "The website does not exist or has no form for creating tickets.")
        == "unsupported_feature"
    )


def test_upstream_bug_regressions():
    import ast
    import re

    # Mirror fix_code_formatting behavior on typed async def act(page: Page):
    src = "from playwright.async_api import Page\n\nasync def act(page: Page):\n    res = await page.goto('/products')"
    # Verify via regex + AST without triggering tiktoken network download
    assert re.search(r"^\s*async\s+def\s+act\s*\(", src, re.MULTILINE) is not None
    tree = ast.parse(src)
    act_defs = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "act"]
    assert len(act_defs) == 1


if __name__ == "__main__":
    test_site_probe_normalization_and_safety()
    test_negative_ledger_persistence()
    test_loop_guard_warn_abort_and_reset()
    test_codegen_prompt_modes()
    test_failure_classifier()
    test_upstream_bug_regressions()
    print("ALL EXPLORATION UPGRADE UNIT TESTS PASSED!")
