"""WebShop 训练集课程探索器（Strict Train/Test Isolation + Progressive Layered Curriculum）。

核心设计原则：
  1. 严格数据隔离（Zero Test Leakage）：
     - 初始化时同时拉取 `/__webshop/tasks?split=train` 与 `/__webshop/tasks?split=test`，
       执行硬断言校验：`task_id`、`reference_asin`、归一化 `instruction_text` 三维交集均为 0，
       且所有探索任务强制满足 `split == "train"`；任何重叠立即抛 `ValueError` 拒绝启动。
     - 审计报告落盘 `train_curriculum_audit.json`，可追溯每轮探索实际使用的 `train` 任务 ID。
  2. 两阶段渐进课程（天然匹配 Atomic Primitives + Composite Workflows 分层架构）：
     - Stage 1（前 3 轮探索，只读建原语）：
       - 轮 0：多页搜索 + 解析商品标题/ASIN/价格 `$XX.XX` + 预算过滤（不下单）；
       - 轮 1：打开商品详情页，读取 Title / Price / Features / Description / 全部可点击选项按钮（不下单）；
       - 轮 2：打开匹配商品，核对属性并点选所需规格选项按钮（color/size/flavor/volume），验证选中态（不下单）。
     - Stage 2（第 3 轮起，端到端 `train` 购物任务 + 客观 Hard Reward 门控）：
       - 跨品类轮询抽样带 `goal_options` 的 `train` 任务，重置当前浏览器 session 至对应 `train` `task_id`，
         完成后校验 `/__webshop/session/state` 的客观 `reward_breakdown`（严禁漏选按钮的半成品轨迹蒸馏入库）。
"""

from __future__ import annotations

import json
import hashlib
import os
import random
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import requests


def _norm_text(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def verify_strict_train_test_isolation(
    train_tasks: list[dict[str, Any]],
    test_tasks: list[dict[str, Any]],
) -> dict[str, Any]:
    """强校验 train 与 test 集合零重叠（task_id / reference_asin / instruction_text）。"""
    if not train_tasks:
        raise ValueError("WebShop train curriculum received an empty train task list.")

    bad_splits = [
        t.get("task_id")
        for t in train_tasks
        if t.get("split") is not None and str(t.get("split")).strip().lower() != "train"
    ]
    if bad_splits:
        raise ValueError(
            f"Strict Train/Test isolation violated: non-train tasks present in train pool: {bad_splits[:5]}"
        )

    train_ids = {str(t.get("task_id") or "").strip() for t in train_tasks if t.get("task_id")}
    test_ids = {str(t.get("task_id") or "").strip() for t in test_tasks if t.get("task_id")}
    overlap_ids = sorted(train_ids & test_ids)

    train_asins = {
        str(t.get("reference_asin") or "").strip()
        for t in train_tasks
        if str(t.get("reference_asin") or "").strip()
    }
    test_asins = {
        str(t.get("reference_asin") or "").strip()
        for t in test_tasks
        if str(t.get("reference_asin") or "").strip()
    }
    overlap_asins = sorted(train_asins & test_asins)

    train_insts = {
        _norm_text(str(t.get("instruction_text") or ""))
        for t in train_tasks
        if _norm_text(str(t.get("instruction_text") or ""))
    }
    test_insts = {
        _norm_text(str(t.get("instruction_text") or ""))
        for t in test_tasks
        if _norm_text(str(t.get("instruction_text") or ""))
    }
    overlap_insts = sorted(train_insts & test_insts)

    if overlap_ids or overlap_asins or overlap_insts:
        raise ValueError(
            "Strict Train/Test isolation violated! "
            f"overlap_task_ids={len(overlap_ids)} ({overlap_ids[:3]}), "
            f"overlap_reference_asins={len(overlap_asins)} ({overlap_asins[:3]}), "
            f"overlap_instructions={len(overlap_insts)}."
        )

    return {
        "strict_isolation_verified": True,
        "train_count": len(train_tasks),
        "test_count": len(test_tasks),
        "train_with_options_count": sum(1 for t in train_tasks if t.get("goal_options")),
        "overlap_task_ids": 0,
        "overlap_reference_asins": 0,
        "overlap_instructions": 0,
    }


@dataclass
class CurriculumTaskSpec:
    stage: str
    task_id: str
    split: str
    category: str
    query: str
    instruction_text: str
    price_upper: float | None
    goal_options: dict[str, str]
    requires_purchase: bool
    prompt: str


class WebShopTrainCurriculum:
    """严格基于 WebShop `train` split 的两阶段课程任务调度器。"""

    def __init__(
        self,
        train_tasks: list[dict[str, Any]],
        test_tasks: list[dict[str, Any]],
        *,
        dataset_source: str = "webshop",
        seed: int = 42,
    ) -> None:
        self.dataset_source = dataset_source
        self.seed = seed
        self.audit = verify_strict_train_test_isolation(train_tasks, test_tasks)
        self.audit["dataset_source"] = dataset_source
        self.audit["seed"] = seed
        self._train_tasks = [dict(t) for t in train_tasks]
        self._allowed_train_ids = {
            str(t.get("task_id") or "").strip() for t in self._train_tasks if t.get("task_id")
        }
        self._ordered_pool = self._build_diverse_ordered_pool(self._train_tasks, seed=seed)
        self._cursor = 0
        self.dispatched_records: list[dict[str, Any]] = []

    def reserve_validation(self, size: int = 15) -> list[dict]:
        """Reserve deterministic task groups from train, before dispatching any task."""
        if self.dispatched_records or hasattr(self, "validation_tasks"):
            raise ValueError("Validation is fixed and must be reserved exactly once before exploration starts.")
        if any(task.get("split") != "train" for task in self._train_tasks):
            raise ValueError("Utility validation requires explicitly labeled train tasks.")
        self.audit["utility_manifest_sha256"] = hashlib.sha256(json.dumps(
            sorted((task["task_id"], task.get("reference_asin", ""), task["instruction_text"])
                   for task in self._train_tasks), ensure_ascii=False
        ).encode()).hexdigest()
        groups: list[list[dict]] = []
        for task in sorted(self._train_tasks, key=lambda t: t["task_id"]):
            matches = [group for group in groups if any(
                (task.get("reference_asin") and task.get("reference_asin") == row.get("reference_asin"))
                or _norm_text(task["instruction_text"]) == _norm_text(row["instruction_text"])
                for row in group)]
            merged = [task]
            for group in matches:
                groups.remove(group)
                merged.extend(group)
            groups.append(merged)
        if len(groups) < 2:
            raise ValueError("At least two independent train groups are needed for validation.")
        groups.sort(key=lambda group: hashlib.sha256(
            f"{self.seed}:{min(t['task_id'] for t in group)}".encode()).hexdigest())
        validation = []
        for group in groups[:-1]:
            if len(validation) + len(group) <= size:
                validation.extend(group)
        if not validation:
            raise ValueError("No train group fits the validation size.")
        ids = {task["task_id"] for task in validation}
        self._train_tasks = [task for task in self._train_tasks if task["task_id"] not in ids]
        self._ordered_pool = self._build_diverse_ordered_pool(self._train_tasks, seed=self.seed)
        self._allowed_explore_ids = {task["task_id"] for task in self._train_tasks}
        self.validation_tasks = validation
        self.audit["train_val_task_ids"] = sorted(ids)
        self.audit["train_val_count"] = len(validation)
        self.audit["train_explore_task_ids"] = sorted(t["task_id"] for t in self._train_tasks)
        return validation

    @classmethod
    def from_server(
        cls,
        base_url: str,
        *,
        seed: int = 42,
        timeout_s: float = 10.0,
    ) -> "WebShopTrainCurriculum":
        base = base_url.rstrip("/")
        tr_resp = requests.get(
            f"{base}/__webshop/tasks", params={"split": "train"}, timeout=timeout_s
        )
        tr_resp.raise_for_status()
        tr_data = tr_resp.json()

        te_resp = requests.get(
            f"{base}/__webshop/tasks", params={"split": "test"}, timeout=timeout_s
        )
        te_resp.raise_for_status()
        te_data = te_resp.json()

        return cls(
            train_tasks=list(tr_data.get("tasks") or []),
            test_tasks=list(te_data.get("tasks") or []),
            dataset_source=str(tr_data.get("dataset_source") or "webshop"),
            seed=seed,
        )

    @staticmethod
    def _has_non_color_size_axis(task: dict[str, Any]) -> bool:
        opts = task.get("goal_options") or {}
        return any(str(k).strip().lower() not in ("color", "size") for k in opts.keys())

    @staticmethod
    def _build_diverse_ordered_pool(
        tasks: list[dict[str, Any]], seed: int
    ) -> list[dict[str, Any]]:
        """优先抽取带 `goal_options` 的高价值训练题，交错编排非 Color/Size 选项轴与多品类，防止写死选项轴。"""
        rng = random.Random(seed)
        diverse_axis = [
            dict(t)
            for t in tasks
            if t.get("goal_options") and WebShopTrainCurriculum._has_non_color_size_axis(t)
        ]
        standard_axis = [
            dict(t)
            for t in tasks
            if t.get("goal_options") and not WebShopTrainCurriculum._has_non_color_size_axis(t)
        ]
        without_opts = [dict(t) for t in tasks if not t.get("goal_options")]
        rng.shuffle(diverse_axis)
        rng.shuffle(standard_axis)
        rng.shuffle(without_opts)

        def _round_robin_by_category(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            buckets: dict[str, list[dict[str, Any]]] = {}
            for it in items:
                cat = str(it.get("category") or "general").strip().lower()
                buckets.setdefault(cat, []).append(it)
            keys = sorted(buckets.keys())
            out: list[dict[str, Any]] = []
            while any(buckets[k] for k in keys):
                for k in keys:
                    if buckets[k]:
                        out.append(buckets[k].pop(0))
            return out

        rr_diverse = _round_robin_by_category(diverse_axis)
        rr_standard = _round_robin_by_category(standard_axis)

        # 交错融合：确保前几轮（尤其 Stage 1 轮 2 选项预选与 Stage 2 前 4 轮）同时覆盖
        # Color/Size 与 Flavor/Style/Fit Type/Pack 等任意动态选项轴
        interleaved_opts: list[dict[str, Any]] = []
        # 轮 0、1 放标准多约束题，轮 2（选项预选基础轮）优先放非 Color/Size 多轴题
        if len(rr_standard) >= 2 and rr_diverse:
            interleaved_opts.append(rr_standard.pop(0))
            interleaved_opts.append(rr_standard.pop(0))
            interleaved_opts.append(rr_diverse.pop(0))
        while rr_diverse or rr_standard:
            if rr_standard:
                interleaved_opts.append(rr_standard.pop(0))
            if rr_diverse:
                interleaved_opts.append(rr_diverse.pop(0))

        return interleaved_opts + _round_robin_by_category(without_opts)

    def next_curriculum_task(self) -> CurriculumTaskSpec:
        """按两阶段课程返回下一道严格来自 `train` split 的探索任务。"""
        idx = self._cursor
        self._cursor += 1
        raw = self._ordered_pool[idx % len(self._ordered_pool)]
        tid = str(raw["task_id"])
        if tid not in getattr(self, "_allowed_explore_ids", self._allowed_train_ids):
            raise ValueError(f"Refusing to dispatch non-train task_id={tid!r}.")

        inst = str(raw.get("instruction_text") or "").strip()
        query = str(raw.get("query") or raw.get("product_category") or "").strip()
        category = str(raw.get("category") or "general").strip()
        price_upper = raw.get("price_upper")
        goal_options = dict(raw.get("goal_options") or {})

        if idx == 0:
            stage = "stage1_search_price_pagination"
            requires_purchase = False
            budget_str = f"${float(price_upper):.2f}" if price_upper is not None else "$50.00"
            prompt = (
                f"[READ-ONLY Foundation Task - Search, Full Title/Price Parsing & Pagination] "
                f"For the shopping need: \"{inst}\" — search for \"{query}\", navigate across at least 2 result pages "
                f"(using 'Next >' when available), parse EVERY listing's ASIN, full product title (read the full item row, "
                f"not just the bare ASIN link text), and numeric price ($XX.XX), then return all candidate items priced "
                f"<= {budget_str} sorted by ascending price. Do NOT click 'Buy Now'."
            )
        elif idx == 1:
            stage = "stage1_inspect_item_details"
            requires_purchase = False
            prompt = (
                f"[READ-ONLY Foundation Task - Inspect Item Page Features, Description & Dynamic Option Axes] "
                f"For the shopping need: \"{inst}\" — search for \"{query}\", open a promising in-budget product page "
                f"(/item/<ASIN>), inspect its displayed Title, Price, Features tab, Description tab, and dynamically parse "
                f"ALL option groups (role='group' / 'Axis: (selected: ...)' headers, NOT hardcoded to Color/Size only) "
                f"along with their clickable option button labels and current selections. Do NOT click 'Buy Now'."
            )
        elif idx == 2:
            stage = "stage1_select_options_staging"
            requires_purchase = False
            opts_desc = (
                ", ".join(f"{k}={v}" for k, v in goal_options.items())
                if goal_options
                else "any matching variant option buttons shown on the item page"
            )
            prompt = (
                f"[READ-ONLY Foundation Task - Generic Data-Driven Option Selection (Stage Without Buying)] "
                f"For the shopping need: \"{inst}\" — search for \"{query}\", open a matching product page within budget, "
                f"verify its Features/Price, and select ALL required clickable option buttons ({opts_desc}) using a "
                f"GENERIC data-driven option selector (taking `required_options: list[str]` such as ['value'] or ['axis=value'], "
                f"matching any option axis like Color/Size/Flavor Name/Style/Fit Type/Pack case-insensitively on the full "
                f"button label, never hardcoding Color/Size branches). Verify readback shows every option selected, and return "
                f"the staged item details. Do NOT click 'Buy Now'."
            )
        else:
            stage = "stage2_end_to_end_train_purchase"
            requires_purchase = True
            prompt = (
                f"WebShop Training Task ({tid}): {inst} "
                "Search for matching products (paginating if needed and parsing full titles + prices), "
                "open promising items to inspect their Features/Description, Price, and ALL dynamic option groups "
                "(any axis such as Color, Size, Flavor Name, Style, Fit Type, Pack, Volume), "
                "select ALL required clickable option buttons and confirm readback, "
                "then click 'Buy Now' to complete the purchase and land on /done."
            )

        spec = CurriculumTaskSpec(
            stage=stage,
            task_id=tid,
            split="train",
            category=category,
            query=query,
            instruction_text=inst,
            price_upper=float(price_upper) if price_upper is not None else None,
            goal_options=goal_options,
            requires_purchase=requires_purchase,
            prompt=prompt,
        )
        self.dispatched_records.append(
            {
                "curriculum_index": idx,
                "stage": stage,
                "task_id": tid,
                "split": "train",
                "category": category,
                "has_options": bool(goal_options),
                "requires_purchase": requires_purchase,
            }
        )
        return spec

    def save_audit(self, store_dir: str) -> str:
        os.makedirs(store_dir, exist_ok=True)
        path = os.path.join(store_dir, "train_curriculum_audit.json")
        payload = {
            **self.audit,
            "dispatched_count": len(self.dispatched_records),
            "dispatched_tasks": self.dispatched_records,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        return path

    async def sync_browser_session(
        self,
        browser: Any,
        base_url: str,
        task_id: str,
    ) -> str:
        """将浏览器 Cookie 与 WebShop 后端 session 同步到指定 `train` task_id 并回到首页。"""
        if task_id not in self._allowed_train_ids:
            raise ValueError(
                f"Strict Train/Test isolation violated: refusing to reset session to non-train task_id={task_id!r}."
            )
        cookies = await browser.context.cookies()
        sid = next(
            (c["value"] for c in cookies if c.get("name") == "webshop_session" and c.get("value")),
            None,
        )
        if not sid:
            sid = uuid4().hex
            host = urlparse(base_url).hostname or "127.0.0.1"
            await browser.context.add_cookies(
                [
                    {
                        "name": "webshop_session",
                        "value": sid,
                        "domain": host,
                        "path": "/",
                        "expires": -1,
                        "httpOnly": True,
                        "secure": False,
                        "sameSite": "Lax",
                    }
                ]
            )
        base = base_url.rstrip("/")
        resp = requests.post(
            f"{base}/__webshop/session/reset",
            cookies={"webshop_session": sid},
            params={"task_id": task_id},
            timeout=5.0,
        )
        resp.raise_for_status()
        await browser.active_page.goto(base_url, wait_until="domcontentloaded")
        return sid

    @staticmethod
    def evaluate_train_purchase_reward(
        base_url: str,
        session_id: str,
        goal_options: dict[str, str],
        min_reward: float = 0.85,
    ) -> tuple[bool, dict[str, Any], str]:
        """客观硬裁判：检查 Stage 2 `train` 购买任务的官方 WebShop 奖励，拦截漏选规格/超预算轨迹。"""
        base = base_url.rstrip("/")
        resp = requests.get(
            f"{base}/__webshop/session/state",
            cookies={"webshop_session": session_id},
            timeout=5.0,
        )
        resp.raise_for_status()
        state = resp.json()
        rb = state.get("reward_breakdown") or {}
        purchased_asin = str(rb.get("purchased_asin") or state.get("purchased_asin") or "").strip()
        reward = float(rb.get("reward", 0.0))
        r_opt = float(rb.get("r_opt", 0.0))
        r_price = float(rb.get("r_price", 0.0))

        reasons: list[str] = []
        if not purchased_asin:
            reasons.append("no purchase completed (/done not reached)")
        if goal_options and r_opt < 1.0:
            reasons.append(f"option selection incomplete (r_opt={r_opt:.2f} < 1.0)")
        if r_price < 1.0:
            reasons.append(f"price constraint violated (r_price={r_price:.2f} < 1.0)")
        if reward < min_reward:
            reasons.append(f"reward={reward:.4f} < {min_reward:.2f}")

        passed = len(reasons) == 0
        summary = (
            f"WebShop train hard verifier PASSED (asin={purchased_asin}, reward={reward:.4f}, r_opt={r_opt:.2f}, r_price={r_price:.2f})"
            if passed
            else f"WebShop train hard verifier REJECTED distillation: {'; '.join(reasons)} (reward={reward:.4f})"
        )
        return passed, state, summary
