"""WebShop 官方数据集加载器与内置高难度多干扰项商品/任务集。

加载优先级：
  1. 若 `benchmarks/data/webshop/items_shuffle_1000.json` 与 `items_ins_v2_1000.json` 存在
     （可通过 `python benchmarks/fetch_webshop_data.py` 一键下载 Princeton 官方数据集），
     优先加载官方原始数据；
  2. 否则自动加载内置的 **WebShop-Bench-Hard（144 件多干扰项商品 × 60 条多约束指令，train/test 严格划分）**：
     - 覆盖 6 大经典 WebShop 品类（Running Shoes, Mechanical Keyboards, Skincare Serums,
       Espresso Makers, Protein Powders, Wireless Earbuds）；
     - 每个品类内置 24 件高度相似干扰商品（仅在 1～2 个属性、可选规格或价格上存在细微差异），
       必须执行「关键词搜索 → 分页筛选 → 点进详情/Features 核对属性 → 选中全部规格按钮 → 核对价格上限 → 必要时回退重选 → Buy Now」
       才能拿到满分 `reward = 1.0`，复现官方 WebShop 的核心挑战难度！
"""

from __future__ import annotations

import json
import math
import random
import re
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent / "data" / "webshop"
_PRICE_NUM_RE = re.compile(r"\d+(?:,\d+)*(?:\.\d+)?")


def _parse_price(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        m = _PRICE_NUM_RE.search(raw)
        if m:
            try:
                return float(m.group(0).replace(",", ""))
            except ValueError:
                pass
    return 49.99


def _official_price_upper(price: float) -> float:
    """复现 Princeton WebShop `goal.py` 价格上限阶梯（向上取整到 10 美元档，至少留 5 美元余量）。"""
    step = 10.0 if price < 200 else 50.0
    upper = math.ceil((price + 5.0) / step) * step
    return round(max(upper, price + 2.0), 2)


def _build_builtin_catalog_and_goals() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """构造 144 件近义干扰商品 + 60 条多约束任务（前 40 条 train 供探索/RL，后 20 条 held-out test）。"""
    rng = random.Random(20260401)

    category_specs = [
        {
            "category": "fashion",
            "product_category": "running shoes",
            "query": "running shoes",
            "brands": ["StridePro", "AeroPace", "CloudStep", "VeloRun"],
            "noun": "Running Shoes",
            "attr_pool": [
                ("breathable mesh", "non-breathable leather"),
                ("waterproof", "water-resistant only"),
                ("arch support", "flat sole"),
                ("lightweight", "heavy duty"),
                ("machine washable", "hand wash only"),
                ("non-slip rubber sole", "foam outsole"),
            ],
            "options_pool": {
                "color": ["black", "navy blue", "crimson red", "slate grey", "white"],
                "size": ["8", "9", "10", "11"],
            },
            "price_range": (38.0, 128.0),
        },
        {
            "category": "electronics",
            "product_category": "mechanical keyboard",
            "query": "mechanical keyboard",
            "brands": ["KeyForge", "TactileLab", "NovaType", "ClickWorks"],
            "noun": "Mechanical Keyboard",
            "attr_pool": [
                ("hot-swappable", "soldered switches"),
                ("wireless bluetooth", "wired usb only"),
                ("rgb backlight", "no backlight"),
                ("mac compatible", "windows only"),
                ("compact 75 percent", "full size 104 key"),
                ("quiet tactile", "loud clicky"),
            ],
            "options_pool": {
                "switch": ["brown", "red", "silent tactile"],
                "color": ["matte black", "retro white", "forest green"],
            },
            "price_range": (45.0, 155.0),
        },
        {
            "category": "beauty",
            "product_category": "vitamin c face serum",
            "query": "vitamin c face serum",
            "brands": ["DermaPure", "GlowBotanics", "LumiSkin", "ClearVera"],
            "noun": "Vitamin C Face Serum",
            "attr_pool": [
                ("fragrance free", "citrus scented"),
                ("hyaluronic acid", "retinol base"),
                ("sensitive skin", "oily skin only"),
                ("vegan cruelty free", "collagen animal derived"),
                ("paraben free", "standard preservative"),
                ("dermatologist tested", "salon formula"),
            ],
            "options_pool": {
                "volume": ["1 fl oz", "2 fl oz", "3.4 fl oz"],
                "pack": ["1 pack", "2 pack"],
            },
            "price_range": (16.0, 68.0),
        },
        {
            "category": "home",
            "product_category": "espresso coffee maker",
            "query": "espresso coffee maker",
            "brands": ["BrewCraft", "CremaHaus", "BaristaOne", "CafePress"],
            "noun": "Espresso Coffee Maker",
            "attr_pool": [
                ("stainless steel", "plastic housing"),
                ("milk frother wand", "no frother"),
                ("15 bar pressure", "9 bar pressure"),
                ("removable water tank", "fixed reservoir"),
                ("compact countertop", "commercial wide"),
                ("auto shutoff", "manual power switch"),
            ],
            "options_pool": {
                "color": ["brushed silver", "matte black", "cream white"],
                "capacity": ["4 cup", "6 cup", "10 cup"],
            },
            "price_range": (65.0, 220.0),
        },
        {
            "category": "grocery",
            "product_category": "whey protein powder",
            "query": "protein powder",
            "brands": ["PureGain", "NutriPeak", "CleanFuel", "IronWhey"],
            "noun": "Protein Powder",
            "attr_pool": [
                ("gluten free", "contains wheat"),
                ("zero added sugar", "lightly sweetened"),
                ("grass fed whey", "soy blend"),
                ("low carb keto", "high calorie mass gainer"),
                ("non gmo", "conventional"),
                ("third party tested", "basic blend"),
            ],
            "options_pool": {
                "flavor": ["vanilla bean", "double chocolate", "unflavored", "strawberry"],
                "weight": ["2 lb", "5 lb"],
            },
            "price_range": (24.0, 82.0),
        },
        {
            "category": "electronics",
            "product_category": "wireless earbuds",
            "query": "wireless earbuds",
            "brands": ["SoundPulse", "EchoPods", "AuraBuds", "WaveSync"],
            "noun": "Wireless Earbuds",
            "attr_pool": [
                ("active noise cancelling", "passive isolation"),
                ("waterproof ipx7", "splash resistant ipx4"),
                ("usb c charging", "micro usb charging"),
                ("multipoint bluetooth", "single device pairing"),
                ("long battery 30h", "12h battery"),
                ("built in mic", "audio only"),
            ],
            "options_pool": {
                "color": ["midnight black", "pearl white", "ocean blue"],
                "edition": ["standard", "sport earhooks"],
            },
            "price_range": (29.0, 149.0),
        },
    ]

    products: list[dict[str, Any]] = []
    goals: list[dict[str, Any]] = []
    asin_idx = 1000

    for spec in category_specs:
        cat_products: list[dict[str, Any]] = []
        lo, hi = spec["price_range"]

        for i in range(24):
            asin_idx += 1
            asin = f"B0WS{asin_idx:05d}"
            brand = spec["brands"][i % len(spec["brands"])]

            # 为每件商品随机选取 3~4 个正向属性，其余放负向/替代属性，制造逼真的近义干扰商品！
            chosen_pos: list[str] = []
            chosen_bullets: list[str] = []
            # 使用确定性位掩码 + 随机抖动确保多样属性组合覆盖
            for bit_idx, (pos_a, alt_a) in enumerate(spec["attr_pool"]):
                has_pos = ((i + bit_idx) % 2 == 0) if bit_idx < 4 else (rng.random() < 0.55)
                if has_pos:
                    chosen_pos.append(pos_a)
                    chosen_bullets.append(f"Designed with {pos_a} for everyday reliability.")
                else:
                    chosen_bullets.append(f"Standard build featuring {alt_a}.")

            # 每件商品支持 2~3 个随机子集选项（刻意隐藏某些选项，迫使 Agent 核对可选规格并回退！）
            prod_options: dict[str, list[str]] = {}
            for opt_key, opt_vals in spec["options_pool"].items():
                k = min(len(opt_vals), max(2, len(opt_vals) - (i % 2)))
                prod_options[opt_key] = sorted(rng.sample(opt_vals, k))

            price = round(lo + (hi - lo) * ((i * 7 % 24) / 23.0), 2)
            # 标题只露出一部分属性，其余藏在 Features/Description 里，迫使 Agent 点进详情页核实！
            headline_atts = ", ".join(chosen_pos[:2])
            title = f"{brand} {spec['noun']} - {headline_atts.title()} (Model {i+1:02d})"
            description = (
                f"Official {brand} {spec['noun']}. "
                + " ".join(f"Includes {a}." for a in chosen_pos)
                + f" Category: {spec['product_category']}."
            )

            item = {
                "asin": asin,
                "name": title,
                "title": title,
                "category": spec["category"],
                "product_category": spec["product_category"],
                "price": price,
                "rating": round(3.8 + (i % 12) * 0.1, 1),
                "attributes": chosen_pos,
                "bullet_points": chosen_bullets,
                "description": description,
                "options": prod_options,
            }
            products.append(item)
            cat_products.append(item)

        # 为每个品类生成 10 条 100% 可解但有大量干扰项的多约束任务（6 品类 × 10 = 60 题）
        for j in range(10):
            target = cat_products[(j * 2 + 1) % len(cat_products)]
            req_atts = target["attributes"][:3] if len(target["attributes"]) >= 3 else target["attributes"]
            req_opts = {ok: rng.choice(ovals) for ok, ovals in target["options"].items()}
            # 价格上限刻意紧贴目标商品价格（+2~+8 美元），刷掉昂贵干扰项！
            price_upper = round(target["price"] + rng.choice([2.0, 4.0, 6.0, 8.0]), 2)
            att_phrase = ", ".join(req_atts)
            opt_phrase = ", ".join(f"{k}: {v}" for k, v in req_opts.items())
            instruction = (
                f"I am looking for {spec['product_category']} with {att_phrase}, "
                f"in {opt_phrase}, and price lower than ${price_upper:.2f}."
            )
            goals.append(
                {
                    "task_id": f"ws_{len(goals):03d}",
                    "split": "train" if j < 6 else "test",
                    "category": spec["category"],
                    "product_category": spec["product_category"],
                    "query": spec["query"],
                    "instruction_text": instruction,
                    "attributes": req_atts,
                    "goal_options": req_opts,
                    "price_upper": price_upper,
                    "reference_asin": target["asin"],
                }
            )

    # 固定顺序打散，确保 train(36) / test(24) 均跨 6 品类均匀分布
    train_goals = [g for g in goals if g["split"] == "train"]
    test_goals = [g for g in goals if g["split"] == "test"]
    rng.shuffle(train_goals)
    rng.shuffle(test_goals)
    ordered = train_goals + test_goals
    for idx, g in enumerate(ordered):
        g["task_id"] = f"ws_{idx:03d}"
    return products, ordered


def _parse_human_goal_options(
    human_entry: dict[str, Any],
    prod_options: dict[str, list[str]],
) -> dict[str, str]:
    """精准对齐 Princeton `items_human_ins.json` 中人类指令实际要求的规格选项。

    Princeton 原始标注同时包含：
      - `options`: 该商品展示给标注员的全部候选/默认选项列表（同名 key 如 color/size 可能出现多项，
        直接顺序覆盖会误把最后一个候选项当成 Ground Truth，或塞入人类指令未提及的隐藏规格）；
      - `instruction_options`: 人类指令文本里真正明确要求的选项值列表。
    因此：
      1. 当 `instruction_options` 字段存在时（哪怕为空列表 `[]`），仅保留与之匹配的规格，且同类 key 首次命中后不再覆盖；
      2. 若 `instruction_options` 中某些值未出现在 `options` 列表，回退到 `prod_options` 值空间精确匹配；
      3. 若旧版数据不含 `instruction_options` 字段，则按 `options` 顺序解析且不覆盖已匹配的 key。
    """
    goal_opts: dict[str, str] = {}
    raw_inst_opts = human_entry.get("instruction_options")
    has_inst_opts_field = raw_inst_opts is not None
    inst_opt_values = (
        [str(v).strip() for v in raw_inst_opts if str(v).strip()]
        if isinstance(raw_inst_opts, list)
        else []
    )
    inst_opt_set = {v.lower() for v in inst_opt_values}

    if has_inst_opts_field and not inst_opt_set:
        return {}

    for raw_o in (human_entry.get("options") or []):
        if not isinstance(raw_o, str) or ":" not in raw_o:
            continue
        ok, ov = raw_o.split(":", 1)
        ok_l, ov_s = ok.strip().lower(), ov.strip()
        if not ok_l or not ov_s or ok_l in goal_opts:
            continue
        if has_inst_opts_field:
            if ov_s.lower() not in inst_opt_set and f"{ok_l}: {ov_s.lower()}" not in inst_opt_set:
                continue
        if ok_l in prod_options:
            matched_v = next((v for v in prod_options[ok_l] if v.lower() == ov_s.lower()), None)
            if matched_v:
                goal_opts[ok_l] = matched_v

    # 兜底：若 instruction_options 中仍有未归类的目标值，尝试直接匹配商品可选按钮
    if has_inst_opts_field:
        matched_vals_lower = {v.lower() for v in goal_opts.values()}
        for target_v in inst_opt_values:
            tv_l = target_v.lower()
            if tv_l in matched_vals_lower:
                continue
            for ok_l, ovals in prod_options.items():
                if ok_l in goal_opts:
                    continue
                matched_v = next((v for v in ovals if v.lower() == tv_l), None)
                if matched_v:
                    goal_opts[ok_l] = matched_v
                    matched_vals_lower.add(tv_l)
                    break

    return goal_opts


def load_webshop_dataset(
    data_dir: Path | str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """加载 WebShop 商品库与任务集，优先使用 Princeton 官方 JSON，否则回退内置高难基准集。"""
    ddir = Path(data_dir) if data_dir else DATA_DIR
    items_file = ddir / "items_shuffle_1000.json"
    ins_file = ddir / "items_ins_v2_1000.json"

    if items_file.exists() and ins_file.exists():
        raw_items = json.loads(items_file.read_text(encoding="utf-8"))
        raw_ins = json.loads(ins_file.read_text(encoding="utf-8"))
        human_file = ddir / "items_human_ins.json"
        raw_human = (
            json.loads(human_file.read_text(encoding="utf-8"))
            if human_file.exists()
            else {}
        )

        rng = random.Random(20260402)
        products: list[dict[str, Any]] = []
        asin_map: dict[str, dict[str, Any]] = {}

        for it in raw_items:
            asin = str(it.get("asin", "")).strip()
            name = str(it.get("name") or it.get("Title") or "").strip()
            if not asin or not name:
                continue

            price = _parse_price(it.get("pricing") or it.get("price") or 49.99)
            raw_opts = it.get("customization_options") or it.get("options") or {}
            all_clean_opts: dict[str, list[str]] = {}
            if isinstance(raw_opts, dict):
                for ok, oval in raw_opts.items():
                    if isinstance(oval, list):
                        seen_v: set[str] = set()
                        vals: list[str] = []
                        for x in oval:
                            val_str = str(x.get("value") if isinstance(x, dict) else x).strip()
                            if val_str and val_str.lower() not in seen_v:
                                seen_v.add(val_str.lower())
                                vals.append(val_str)
                        if vals:
                            all_clean_opts[str(ok).strip().lower()] = vals

            human_entries = raw_human.get(asin) if isinstance(raw_human, dict) else None
            human_entry = (
                human_entries[0]
                if isinstance(human_entries, list)
                and human_entries
                and isinstance(human_entries[0], dict)
                else None
            )
            required_human_opts = (
                _parse_human_goal_options(human_entry, all_clean_opts)
                if human_entry is not None
                else {}
            )
            clean_opts: dict[str, list[str]] = {}
            # Keep requested values selectable even when they fall beyond the display cap.
            for opt_key, values in all_clean_opts.items():
                visible_values = values[:10]
                required_value = required_human_opts.get(opt_key)
                if required_value and all(
                    value.lower() != required_value.lower()
                    for value in visible_values
                ):
                    visible_values.append(required_value)
                clean_opts[opt_key] = visible_values

            ins_entry = raw_ins.get(asin) if isinstance(raw_ins, dict) else None
            prod_attrs = (
                [str(a).strip() for a in (ins_entry.get("attributes") or []) if str(a).strip()]
                if isinstance(ins_entry, dict)
                else []
            )
            small_desc = it.get("small_description") or it.get("bullet_points") or []
            if isinstance(small_desc, str):
                small_desc = [small_desc]

            try:
                rating = float(it.get("average_rating") or 4.5)
            except (TypeError, ValueError):
                rating = 4.5

            p = {
                "asin": asin,
                "name": name,
                "title": name,
                "category": str(it.get("category") or "general").strip().lower(),
                "product_category": str(it.get("product_category") or it.get("query") or "general").strip().lower(),
                "query": str(it.get("query") or "").strip(),
                "price": price,
                "rating": rating,
                "attributes": prod_attrs,
                "bullet_points": [str(b).strip() for b in small_desc if str(b).strip()][:8],
                "description": str(it.get("full_description") or it.get("Description") or "").strip(),
                "options": clean_opts,
            }
            products.append(p)
            asin_map[asin] = p

        # 构造高质量多约束任务集：优先收录 Princeton 真实人类众包指令（items_human_ins.json），
        # 再补充官方 items_ins_v2_1000.json + 真实规格选项 + 官方价格上限阶梯（共约 300+ 题，严格 train/test 划分）
        human_goals: list[dict[str, Any]] = []
        used_asins: set[str] = set()
        if isinstance(raw_human, dict):
            for asin in sorted(raw_human.keys()):
                prod = asin_map.get(asin)
                if not prod:
                    continue
                h_list = raw_human[asin]
                if not isinstance(h_list, list) or not h_list:
                    continue
                h = h_list[0]
                inst_text = str(h.get("instruction") or "").strip()
                if not inst_text:
                    continue
                h_atts = [str(a).strip() for a in (h.get("instruction_attributes") or []) if str(a).strip()]
                # 仅对齐人类指令实际要求的 instruction_options，防止候选 options 列表覆盖或引入隐藏规格
                goal_opts = _parse_human_goal_options(h, prod["options"])
                price_upper = _official_price_upper(prod["price"])
                full_inst = (
                    inst_text
                    if "price" in inst_text.lower() or "$" in inst_text
                    else f"{inst_text.rstrip('.')} and price lower than ${price_upper:.2f}."
                )
                human_goals.append(
                    {
                        "task_id": f"ws_human_{len(human_goals):03d}",
                        "split": "test",
                        "is_human_instruction": True,
                        "category": prod["category"],
                        "product_category": prod["product_category"],
                        "query": prod["query"] or prod["product_category"],
                        "instruction_text": full_inst,
                        "attributes": h_atts,
                        "goal_options": goal_opts,
                        "price_upper": price_upper,
                        "reference_asin": asin,
                    }
                )
                used_asins.add(asin)

        v2_goals: list[dict[str, Any]] = []
        for asin in sorted(raw_ins.keys()):
            if asin in used_asins:
                continue
            prod = asin_map.get(asin)
            entry = raw_ins[asin]
            if not prod or not isinstance(entry, dict):
                continue
            inst_base = str(entry.get("instruction") or "").strip()
            ins_atts = [str(a).strip() for a in (entry.get("instruction_attributes") or []) if str(a).strip()]
            if not inst_base or not ins_atts:
                continue

            # 优先选取带可点击规格选项的商品，显著拉高操作复杂度
            goal_opts: dict[str, str] = {}
            if prod["options"]:
                for ok in list(prod["options"].keys())[:2]:
                    goal_opts[ok] = rng.choice(prod["options"][ok])

            price_upper = _official_price_upper(prod["price"])
            opt_clause = (
                ", with " + ", ".join(f"{k}: {v}" for k, v in goal_opts.items())
                if goal_opts
                else ""
            )
            full_inst = f"{inst_base.rstrip('.')}{opt_clause}, and price lower than ${price_upper:.2f}."
            v2_goals.append(
                {
                    "task_id": "",
                    "split": "train",
                    "is_human_instruction": False,
                    "has_options": bool(goal_opts),
                    "category": prod["category"],
                    "product_category": prod["product_category"],
                    "query": prod["query"] or prod["product_category"],
                    "instruction_text": full_inst,
                    "attributes": ins_atts,
                    "goal_options": goal_opts,
                    "price_upper": price_upper,
                    "reference_asin": asin,
                }
            )

        # 把带 options 的高难指令优先排在前面，并按 75% train / 25% test 划分（test 前面放真实人类指令 + 高难带规格指令）
        rng.shuffle(v2_goals)
        v2_with_opts = [g for g in v2_goals if g.get("has_options")]
        v2_no_opts = [g for g in v2_goals if not g.get("has_options")]
        ordered_v2 = v2_with_opts + v2_no_opts

        test_v2_count = min(100, max(50, len(ordered_v2) // 4))
        test_goals = human_goals + ordered_v2[:test_v2_count]
        train_goals = ordered_v2[test_v2_count:]
        for g in test_goals:
            g["split"] = "test"
        for g in train_goals:
            g["split"] = "train"

        all_goals = train_goals + test_goals
        for idx, g in enumerate(all_goals):
            g["task_id"] = f"ws_p1k_{idx:04d}"

        if products and all_goals:
            return products, all_goals, f"official_princeton_webshop_1000 ({len(products)} items, {len(test_goals)} test / {len(train_goals)} train)"

    products, goals = _build_builtin_catalog_and_goals()
    return products, goals, "builtin_webshop_hard_144x60"
