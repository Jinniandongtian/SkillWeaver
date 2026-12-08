"""独立 RAG 技能路由离线消融评测基准（BM25 vs Dense vs Hybrid-RRF vs Hybrid-RRF+Rerank）。

构造 30 个贴近企业内部 Web 运营后台的真实技能库 + 45 条标注评测 Query：
  - 15 条口语/业务意图改写 Query（检验 Dense 语义泛化）
  - 10 条精确字段/参数/符号术语 Query（检验 Code-Aware BM25 词法精度）
  - 10 条近义干扰技能精细区分 Query（检验 Cross-Encoder Rerank 精排）
  - 10 条库外负样本 Query（检验置信度阈值门控防误召回 / 抑制负迁移）

运行命令（SkillWeaver 目录下）：
    PYTHONPATH=. .venv/bin/python eval_retrieval_benchmark.py
"""

from __future__ import annotations

import json
import os
from typing import Any

from skillweaver.retrieval.hybrid_router import HybridSkillRouter, RetrievalMode

# ==============================================================================
# 1. 30 个企业内部运营后台技能库（含多组易混淆近义技能，真实模拟技能库膨胀场景）
# ==============================================================================
BENCHMARK_SKILLS: list[dict[str, Any]] = [
    # --- 订单模块 (7) ---
    {"name": "update_order_status", "args": {"order_number": {}, "new_status": {}, "tracking_number": {}, "internal_note": {}}, "docstring": "Update an existing order status (pending/paid/shipped/completed/refunded), fill tracking_number, and save internal_note on /orders/{order_number}."},
    {"name": "filter_orders", "args": {"search_text": {}, "status": {}}, "docstring": "Search and filter the /orders table by customer name, SKU, order number, and status dropdown."},
    {"name": "cancel_unpaid_order", "args": {"order_number": {}, "cancel_reason": {}}, "docstring": "Cancel a pending unpaid order before payment capture and record cancel_reason."},
    {"name": "split_order_shipment", "args": {"order_number": {}, "sku_quantities": {}}, "docstring": "Split a multi-item order into two separate warehouse fulfillment packages."},
    {"name": "update_shipping_address", "args": {"order_number": {}, "recipient_name": {}, "street_address": {}, "postal_code": {}}, "docstring": "Modify the delivery street_address and postal_code of an unshipped order before carrier pickup."},
    {"name": "resend_order_confirmation_email", "args": {"order_number": {}, "customer_email": {}}, "docstring": "Trigger a fresh order confirmation email receipt to the customer_email address."},
    {"name": "export_orders_csv", "args": {"start_date": {}, "end_date": {}, "status": {}}, "docstring": "Download a CSV spreadsheet of orders filtered by date range and status."},
    # --- 商品与库存模块 (7) ---
    {"name": "create_product", "args": {"sku": {}, "product_name": {}, "category": {}, "price": {}, "stock": {}}, "docstring": "Add a brand-new product SKU with product_name, category, price, and initial stock on /products."},
    {"name": "update_product_pricing", "args": {"sku": {}, "price": {}, "discount_pct": {}}, "docstring": "Change list price and promotional discount_pct percentage for an existing product on /products/{sku}."},
    {"name": "adjust_product_stock", "args": {"sku": {}, "stock_delta": {}, "warehouse_bin": {}}, "docstring": "Replenish or deduct inventory stock quantity for a SKU at a specific warehouse_bin."},
    {"name": "filter_products_catalog", "args": {"query": {}, "category": {}, "low_stock_only": {}}, "docstring": "Browse and filter /products catalog by SKU, keyword, category, or low stock alert flag."},
    {"name": "archive_discontinued_product", "args": {"sku": {}, "archive_reason": {}}, "docstring": "Hide and archive an end-of-life product SKU so it can no longer be purchased."},
    {"name": "bulk_apply_category_discount", "args": {"category": {}, "discount_pct": {}, "campaign_code": {}}, "docstring": "Apply a store-wide promotional discount_pct across every SKU in a given category."},
    {"name": "upload_product_datasheet", "args": {"sku": {}, "spec_pdf_url": {}}, "docstring": "Attach a technical specification PDF manual link to a product detail page."},
    # --- 售后工单与退款模块 (6) ---
    {"name": "resolve_support_ticket", "args": {"ticket_ref": {}, "assignee": {}, "resolution_note": {}, "refund_order": {}}, "docstring": "Assign an after-sales ticket on /tickets/{ticket_ref}, mark status resolved, write resolution_note, and optionally check refund_order."},
    {"name": "escalate_ticket_to_tier2", "args": {"ticket_ref": {}, "escalation_reason": {}, "severity": {}}, "docstring": "Escalate an unresolved high-priority customer ticket to Tier-2 engineering/ops queue."},
    {"name": "filter_support_tickets", "args": {"keyword": {}, "status": {}, "priority": {}}, "docstring": "Search and filter the /tickets queue by issue keyword, ticket status, and priority level."},
    {"name": "issue_partial_refund", "args": {"order_number": {}, "refund_amount": {}, "refund_reason": {}}, "docstring": "Credit a partial monetary refund_amount back to the buyer payment method without cancelling the full order."},
    {"name": "approve_rma_return_label", "args": {"ticket_ref": {}, "carrier": {}}, "docstring": "Approve a Return Merchandise Authorization (RMA) and generate a prepaid return shipping label."},
    {"name": "merge_duplicate_tickets", "args": {"primary_ticket_ref": {}, "duplicate_ticket_ref": {}}, "docstring": "Combine two duplicate customer support tickets into one thread while preserving history."},
    # --- 客户、促销与系统运维模块 (10) ---
    {"name": "lookup_customer_profile", "args": {"customer_email": {}}, "docstring": "Fetch a customer account profile, lifetime spend, VIP tier, and past order summary."},
    {"name": "ban_fraudulent_account", "args": {"customer_email": {}, "fraud_evidence": {}}, "docstring": "Suspend and blocklist a fraudulent buyer account from placing future orders."},
    {"name": "issue_store_coupon", "args": {"coupon_code": {}, "discount_pct": {}, "min_spend": {}, "expiry_date": {}}, "docstring": "Create a single-use or multi-use promotional voucher coupon_code with expiry_date."},
    {"name": "deactivate_coupon_code", "args": {"coupon_code": {}}, "docstring": "Immediately expire and disable an active promotional voucher code."},
    {"name": "generate_vat_invoice_pdf", "args": {"order_number": {}, "tax_id": {}, "company_name": {}}, "docstring": "Generate and download a formal VAT tax invoice PDF document for a business order."},
    {"name": "sync_carrier_tracking_events", "args": {"tracking_number": {}, "carrier_code": {}}, "docstring": "Force a manual refresh of courier tracking milestones from the logistics provider."},
    {"name": "create_warehouse_transfer", "args": {"sku": {}, "from_warehouse": {}, "to_warehouse": {}, "qty": {}}, "docstring": "Schedule an inter-warehouse stock transfer shipment between fulfillment centers."},
    {"name": "audit_price_change_history", "args": {"sku": {}, "days_back": {}}, "docstring": "Inspect historical price and discount audit logs for a given product SKU."},
    {"name": "update_ops_staff_role", "args": {"staff_username": {}, "role_level": {}}, "docstring": "Grant or revoke internal admin portal permissions for an operations team member."},
    {"name": "configure_low_stock_threshold", "args": {"category": {}, "min_units": {}, "alert_email": {}}, "docstring": "Set the automatic low-inventory warning threshold and alert_email recipient for a category."},
]

# ==============================================================================
# 2. 45 条评测 Query（35 正样本 + 10 负样本）
# ==============================================================================
BENCHMARK_QUERIES: list[dict[str, Any]] = [
    # --- A. 业务口语与语义改写（15 条，考验 Dense 语义理解）---
    {"query": "Mark parcel ORD-2026-001 as dispatched with SF Express waybill SF999001", "expected": "update_order_status", "slice": "semantic"},
    {"query": "Show me all orders currently paid and waiting to go out", "expected": "filter_orders", "slice": "semantic"},
    {"query": "Buyer never paid for ORD-2026-009, void the purchase before fulfillment", "expected": "cancel_unpaid_order", "slice": "semantic"},
    {"query": "Customer typed the wrong apartment number before we shipped their box, fix destination", "expected": "update_shipping_address", "slice": "semantic"},
    {"query": "Add a brand new USB-C dock item to our online store catalog", "expected": "create_product", "slice": "semantic"},
    {"query": "Put SKU-1001 on a 20% off sale and lower its retail price", "expected": "update_product_pricing", "slice": "semantic"},
    {"query": "We just received 50 more headsets at the warehouse, add them to inventory count", "expected": "adjust_product_stock", "slice": "semantic"},
    {"query": "This model is end-of-life and discontinued, take it off the storefront", "expected": "archive_discontinued_product", "slice": "semantic"},
    {"query": "Close complaint TKT-501, assign it to ops_kai, and refund the linked purchase", "expected": "resolve_support_ticket", "slice": "semantic"},
    {"query": "This angry VIP case is too complex for Tier 1, hand it over to senior engineers", "expected": "escalate_ticket_to_tier2", "slice": "semantic"},
    {"query": "Give Eva Sun $15 back for late delivery without cancelling the whole order", "expected": "issue_partial_refund", "slice": "semantic"},
    {"query": "Buyer wants to send back a broken keyboard, authorize return and print prepaid slip", "expected": "approve_rma_return_label", "slice": "semantic"},
    {"query": "Check how much Alice Chen has spent in total and whether she is a VIP buyer", "expected": "lookup_customer_profile", "slice": "semantic"},
    {"query": "Lock out this scammer email account so they cannot place any more orders", "expected": "ban_fraudulent_account", "slice": "semantic"},
    {"query": "David needs a corporate tax receipt PDF with his company tax number for ORD-2026-004", "expected": "generate_vat_invoice_pdf", "slice": "semantic"},

    # --- B. 精确参数 / 符号术语查询（10 条，考验 Code-Aware BM25）---
    {"query": "Set tracking_number and internal_note on ORD-2026-004", "expected": "update_order_status", "slice": "lexical"},
    {"query": "Update discount_pct to 15 on SKU-1002", "expected": "update_product_pricing", "slice": "lexical"},
    {"query": "Apply stock_delta +30 at warehouse_bin B-12 for SKU-1007", "expected": "adjust_product_stock", "slice": "lexical"},
    {"query": "Set resolution_note and refund_order=True on ticket_ref TKT-505", "expected": "resolve_support_ticket", "slice": "lexical"},
    {"query": "Run bulk campaign_code WINTER26 discount_pct across accessories", "expected": "bulk_apply_category_discount", "slice": "lexical"},
    {"query": "Attach spec_pdf_url manual for SKU-1009", "expected": "upload_product_datasheet", "slice": "lexical"},
    {"query": "Pull courier milestones via carrier_code SF and tracking_number SF100928371", "expected": "sync_carrier_tracking_events", "slice": "lexical"},
    {"query": "Schedule from_warehouse SZ to_warehouse SH transfer for SKU-1003", "expected": "create_warehouse_transfer", "slice": "lexical"},
    {"query": "Create voucher coupon_code SAVE10 with min_spend 100 and expiry_date 2026-12-31", "expected": "issue_store_coupon", "slice": "lexical"},
    {"query": "Update alert_email and min_units threshold for electronics", "expected": "configure_low_stock_threshold", "slice": "lexical"},

    # --- C. 近义易混淆技能精细区分（10 条，考验 Cross-Encoder Rerank）---
    {"query": "Do NOT refund the order yet—just combine duplicate ticket TKT-509 into TKT-501", "expected": "merge_duplicate_tickets", "slice": "disambig"},
    {"query": "Export last month's shipped orders as a downloadable CSV spreadsheet", "expected": "export_orders_csv", "slice": "disambig"},
    {"query": "Break order ORD-2026-009 into two boxes because half the items ship from another warehouse", "expected": "split_order_shipment", "slice": "disambig"},
    {"query": "Customer lost their receipt email—re-send the order confirmation email for ORD-2026-003", "expected": "resend_order_confirmation_email", "slice": "disambig"},
    {"query": "Turn off expired promo voucher SUMMER20 immediately so shoppers can't apply it", "expected": "deactivate_coupon_code", "slice": "disambig"},
    {"query": "List all electronics items in the catalog that are running low on stock", "expected": "filter_products_catalog", "slice": "disambig"},
    {"query": "Show all high-priority open after-sales tickets waiting in the support queue", "expected": "filter_support_tickets", "slice": "disambig"},
    {"query": "Review who changed the price and discount of SKU-1001 over the past 30 days", "expected": "audit_price_change_history", "slice": "disambig"},
    {"query": "Promote ops_mei to senior administrator permissions on the internal portal", "expected": "update_ops_staff_role", "slice": "disambig"},
    {"query": "Give a 10% holiday discount to every product in the home category at once", "expected": "bulk_apply_category_discount", "slice": "disambig"},

    # --- D. 库外负样本（10 条，库里完全没有对应技能，专门考验阈值门控防误召回！）---
    {"query": "Restart the production Kubernetes ingress pods in us-west-2", "expected": None, "slice": "negative"},
    {"query": "Book a conference room on the 5th floor for Friday afternoon sprint review", "expected": None, "slice": "negative"},
    {"query": "Run monthly employee payroll direct deposit for the engineering department", "expected": None, "slice": "negative"},
    {"query": "Approve John Doe's annual PTO vacation request in HR Workday", "expected": None, "slice": "negative"},
    {"query": "Rotate the PostgreSQL master database TLS certificate", "expected": None, "slice": "negative"},
    {"query": "Publish a new recruitment job posting for Machine Learning Intern on LinkedIn", "expected": None, "slice": "negative"},
    {"query": "Renew the corporate office building Wi-Fi firewall subscription", "expected": None, "slice": "negative"},
    {"query": "Translate the company privacy policy into German and Japanese", "expected": None, "slice": "negative"},
    {"query": "Reimburse travel flight receipts submitted by the sales team", "expected": None, "slice": "negative"},
    {"query": "Generate a quarterly board slide deck summarizing competitor stock prices", "expected": None, "slice": "negative"},
]


def evaluate_mode(router: HybridSkillRouter, mode: RetrievalMode, top_k: int = 3) -> dict[str, Any]:
    pos_total = 0
    r1_hits = 0
    r3_hits = 0
    mrr5_sum = 0.0
    neg_total = 0
    neg_rejected = 0
    latencies: list[float] = []
    slice_stats: dict[str, dict[str, int]] = {}
    misses: list[dict[str, Any]] = []

    for item in BENCHMARK_QUERIES:
        q = item["query"]
        expected = item["expected"]
        sl = item["slice"]
        res = router.retrieve(q, BENCHMARK_SKILLS, top_k=top_k, mode=mode, apply_gate=True)
        latencies.append(res.latency_ms)

        ranked_selected = [s["name"] for s in res.selected_skills]
        ranked_all = [c.name for c in res.candidates]

        if expected is None:
            neg_total += 1
            if len(ranked_selected) == 0:
                neg_rejected += 1
            else:
                misses.append({"slice": sl, "query": q, "expected": None, "got": ranked_selected[:2]})
        else:
            pos_total += 1
            slice_stats.setdefault(sl, {"r1": 0, "r3": 0, "n": 0})
            slice_stats[sl]["n"] += 1
            if ranked_selected and ranked_selected[0] == expected:
                r1_hits += 1
                slice_stats[sl]["r1"] += 1
            if expected in ranked_selected[:3]:
                r3_hits += 1
                slice_stats[sl]["r3"] += 1
            else:
                misses.append({"slice": sl, "query": q, "expected": expected, "got": ranked_selected[:3]})
            if expected in ranked_all[:5]:
                mrr5_sum += 1.0 / (ranked_all[:5].index(expected) + 1)

    return {
        "mode": mode,
        "recall_at_1": round(r1_hits / pos_total, 4),
        "recall_at_3": round(r3_hits / pos_total, 4),
        "mrr_at_5": round(mrr5_sum / pos_total, 4),
        "neg_reject_acc": round(neg_rejected / neg_total, 4),
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2),
        "slice_r1": {k: round(v["r1"] / v["n"], 4) for k, v in slice_stats.items()},
        "misses_count": len(misses),
        "sample_misses": misses[:5],
    }


def main() -> None:
    router = HybridSkillRouter(
        min_rerank_prob=0.45,
        min_dense_score=0.60,
        min_bm25_score=3.5,
        allow_offline_fallback=False,
    )
    # 预热 ONNX 模型与技能库向量缓存，测真实在线稳态检索耗时
    _ = router.retrieve("warmup query", BENCHMARK_SKILLS, top_k=3, mode="hybrid_rerank")

    modes: list[RetrievalMode] = ["bm25", "dense", "hybrid_rrf", "hybrid_rerank"]
    report = {}
    print(f"{'Mode':<15} | {'Recall@1':>8} | {'Recall@3':>8} | {'MRR@5':>8} | {'NegReject':>9} | {'Avg ms':>7}")
    print("-" * 72)
    for m in modes:
        metrics = evaluate_mode(router, m, top_k=3)
        report[m] = metrics
        print(
            f"{m:<15} | {metrics['recall_at_1']*100:>7.1f}% | {metrics['recall_at_3']*100:>7.1f}% | "
            f"{metrics['mrr_at_5']:>8.4f} | {metrics['neg_reject_acc']*100:>8.1f}% | {metrics['avg_latency_ms']:>6.1f}ms"
        )
    os.makedirs("logs", exist_ok=True)
    with open("logs/retrieval_benchmark.json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    print("\nSaved detailed benchmark report to logs/retrieval_benchmark.json")


if __name__ == "__main__":
    main()
