"""Unit tests for Phase 2 Upgrade 2: CodeAwareBM25, RRF, HybridSkillRouter, and KnowledgeBase integration."""

import asyncio

from skillweaver.retrieval.bm25 import CodeAwareBM25, tokenize_code_and_text
from skillweaver.retrieval.hybrid_router import (
    HybridSkillRouter,
    OfflineFallbackDenseBackend,
    OfflineFallbackRerankBackend,
    build_skill_lexical_doc,
    build_skill_semantic_doc,
)
from skillweaver.retrieval.rrf import reciprocal_rank_fusion

SAMPLE_SKILLS = [
    {
        "name": "update_order_status",
        "args": {"order_number": {"type": "string"}, "new_status": {"type": "string"}, "tracking_number": {"type": "string"}},
        "docstring": "Update an existing order status, tracking_number, and internal note on /orders detail page.",
        "source": 'async def update_order_status(page, order_number, new_status, tracking_number=""):\n    await page.goto(f"/orders/{order_number}")',
    },
    {
        "name": "create_product",
        "args": {"sku": {"type": "string"}, "product_name": {"type": "string"}, "price": {"type": "number"}, "stock": {"type": "integer"}},
        "docstring": "Create a new product entry in the /products catalog with SKU, name, category, price, and stock.",
        "source": 'async def create_product(page, sku, product_name, price, stock):\n    await page.goto("/products")',
    },
    {
        "name": "update_product_inventory",
        "args": {"sku": {"type": "string"}, "price": {"type": "number"}, "stock": {"type": "integer"}, "discount_pct": {"type": "integer"}},
        "docstring": "Modify price, stock quantity, and discount_pct for an existing product on /products/{sku}.",
        "source": 'async def update_product_inventory(page, sku, price, stock, discount_pct):\n    await page.goto(f"/products/{sku}")',
    },
    {
        "name": "resolve_support_ticket",
        "args": {"ticket_ref": {"type": "string"}, "assignee": {"type": "string"}, "resolution_note": {"type": "string"}, "refund_order": {"type": "boolean"}},
        "docstring": "Assign an after-sales ticket, set status to resolved, record resolution_note, and optionally refund linked order.",
        "source": 'async def resolve_support_ticket(page, ticket_ref, assignee, resolution_note, refund_order=False):\n    await page.goto(f"/tickets/{ticket_ref}")',
    },
    {
        "name": "filter_orders",
        "args": {"search_text": {"type": "string"}, "status": {"type": "string"}},
        "docstring": "Filter orders table on /orders by keyword (order number, customer, SKU) and order status.",
        "source": 'async def filter_orders(page, search_text="", status="all"):\n    await page.goto("/orders")',
    },
]


def test_code_aware_tokenizer_and_bm25():
    toks = tokenize_code_and_text("update_order_status discountPct tracking_no SKU-1001")
    assert "update_order_status" in toks
    assert "update" in toks and "order" in toks and "status" in toks
    assert "discount" in toks and "pct" in toks
    assert "tracking_no" in toks and "tracking" in toks

    docs = [build_skill_lexical_doc(s) for s in SAMPLE_SKILLS]
    bm25 = CodeAwareBM25().fit(docs)
    scores = bm25.score_all("Set discount_pct to 15 and update stock for SKU-1001")
    best_idx = max(range(len(scores)), key=lambda i: scores[i])
    assert SAMPLE_SKILLS[best_idx]["name"] == "update_product_inventory", scores


def test_rrf_fusion_math():
    r1 = ["a", "b", "c"]
    r2 = ["b", "a", "d"]
    fused = reciprocal_rank_fusion([r1, r2], weights=[1.0, 1.0], k=60)
    # a: 1/61 + 1/62, b: 1/62 + 1/61 -> equal and both beat c and d
    assert abs(fused["a"] - fused["b"]) < 1e-12
    assert fused["a"] > fused["c"]
    assert fused["a"] > fused["d"]
    assert abs(fused["a"] - (1 / 61 + 1 / 62)) < 1e-12


def test_hybrid_router_all_modes_and_gate():
    router = HybridSkillRouter(
        dense_backend=OfflineFallbackDenseBackend(),
        rerank_backend=OfflineFallbackRerankBackend(),
        min_rerank_prob=0.30,
    )

    for mode in ("bm25", "dense", "hybrid_rrf", "hybrid_rerank"):
        res = router.retrieve(
            "Ship order ORD-2026-001 and set tracking_number SF999001",
            SAMPLE_SKILLS,
            top_k=2,
            mode=mode,  # type: ignore[arg-type]
        )
        assert res.selected_skills, f"mode={mode} returned empty"
        assert res.selected_skills[0]["name"] == "update_order_status", (mode, res.candidates)

    # Negative out-of-scope query should be rejected by gate
    neg = router.retrieve(
        "Export quarterly tax audit PDF invoice for accounting payroll compliance",
        SAMPLE_SKILLS,
        top_k=2,
        mode="hybrid_rerank",
        apply_gate=True,
    )
    assert neg.selected_skills == [], neg.candidates
    assert neg.gate_triggered is True


def test_semantic_doc_strips_usage_log():
    noisy = {
        "name": "mark_order_as_shipped",
        "args": {"order_reference": {"type": "string"}},
        "docstring": "Mark an order as shipped.\n\nUsage log:\n* Attempt 1: very long noisy trial log...",
    }
    sem = build_skill_semantic_doc(noisy)
    assert "Mark an order as shipped." in sem
    assert "Usage log" not in sem


def test_knowledge_base_hybrid_integration():
    from skillweaver.create_skill_library_prompt import create_skill_library_prompt
    from skillweaver.knowledge_base.knowledge_base import KnowledgeBase

    code = "\n\n".join(
        f'async def {s["name"]}(page, x: str = ""):\n    """{s["docstring"]}"""\n    await page.goto("/")'
        for s in SAMPLE_SKILLS
    )
    kb = KnowledgeBase(code=code)
    router = HybridSkillRouter(
        dense_backend=OfflineFallbackDenseBackend(),
        rerank_backend=OfflineFallbackRerankBackend(),
    )
    fns, fns_str, reason = kb.retrieve_hybrid(
        "Assign ticket TKT-501 and add resolution_note",
        top_k=2,
        mode="hybrid_rerank",
        router=router,
    )
    assert fns and fns[0]["name"] == "resolve_support_ticket"
    assert "resolve_support_ticket" in fns_str
    assert kb.last_retrieval_trace is not None and kb.last_retrieval_trace["mode"] == "hybrid_rerank"

    # Test mode must always retain target function even if query wording is unusual
    fns_test, _, _ = asyncio.run(
        create_skill_library_prompt(
            {"type": "test", "function_name": "create_product", "function_args": {}},
            kb,
            lm=None,  # type: ignore[arg-type]
            as_reference_only=False,
            enable_retrieval_module_for_exploration=True,
            retrieval_mode="bm25",
            retrieval_top_k=1,
        )
    )
    assert any(f["name"] == "create_product" for f in fns_test)


if __name__ == "__main__":
    test_code_aware_tokenizer_and_bm25()
    test_rrf_fusion_math()
    test_hybrid_router_all_modes_and_gate()
    test_semantic_doc_strips_usage_log()
    test_knowledge_base_hybrid_integration()
    print("ALL HYBRID RETRIEVAL UNIT TESTS PASSED!")
