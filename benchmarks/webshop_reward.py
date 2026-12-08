"""Princeton WebShop（NeurIPS 2022, Yao et al.）官方多维连续奖励评测器。

严格遵循原论文 Section 2.2 公式：
    r = r_type * (|U_att ∩ Y_att| + |U_opt ∩ Y_opt| + 1[y_price <= u_price])
               / (|U_att| + |U_opt| + 1)

其中：
  - r_type ∈ {0.0, 0.1, 0.5, 1.0}：商品类别与标题词元匹配门控（买错品类直接重罚至 0.1）；
  - r_att：目标属性（instruction_attributes）在选中商品属性/标题/卖点中的覆盖率；
  - r_opt：目标规格选项（instruction_options，如 color/size/pack）在点击购买前选中的匹配率；
  - r_price：价格上限硬约束（price <= price_upper）；
  - Full Success (SR)：r == 1.0（全部约束 100% 满足）。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _normalize(text: str) -> str:
    return " ".join(_TOKEN_RE.findall((text or "").lower()))


def _token_set(text: str) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def _fuzzy_match(target: str, corpus_text: str, corpus_items: list[str]) -> bool:
    """兼容 WebShop 官方短语包含与词元覆盖匹配（避免大小写/连字符微差导致的假阴性）。"""
    t_norm = _normalize(target)
    if not t_norm:
        return True
    if t_norm in corpus_text:
        return True
    for item in corpus_items:
        if t_norm == _normalize(item) or t_norm in _normalize(item):
            return True
    t_toks = _token_set(target)
    if not t_toks:
        return True
    c_toks = _token_set(corpus_text)
    # 所有非停用词元均出现在商品文本中亦视为命中
    stop = {"the", "a", "an", "for", "of", "with", "and", "or", "in", "to"}
    meaningful = t_toks - stop
    if meaningful and meaningful.issubset(c_toks):
        return True
    return False


def get_type_reward(
    purchased_product: dict[str, Any],
    goal: dict[str, Any],
) -> float:
    """复现 WebShop `get_type_reward`：校验商品品类与查询关键词匹配度。"""
    p_cat = _normalize(str(purchased_product.get("category", "")))
    g_cat = _normalize(str(goal.get("category", "")))
    p_subcat = _normalize(str(purchased_product.get("product_category", "")))
    g_subcat = _normalize(str(goal.get("product_category", "")))

    p_title_toks = _token_set(str(purchased_product.get("name", "")) + " " + str(purchased_product.get("title", "")))
    g_query_toks = _token_set(str(goal.get("query", ""))) - {"a", "an", "the", "for", "with", "and", "of", "in"}

    query_overlap = (
        len(p_title_toks & g_query_toks) / len(g_query_toks)
        if g_query_toks
        else 1.0
    )

    if g_subcat and p_subcat and g_subcat == p_subcat:
        return 1.0
    if g_cat and p_cat and g_cat == p_cat:
        if query_overlap >= 0.4:
            return 1.0
        return 0.5
    if query_overlap >= 0.6:
        return 0.5
    return 0.1


@dataclass
class WebShopRewardBreakdown:
    reward: float
    success: bool
    r_type: float
    r_att: float
    r_opt: float
    r_price: float
    matched_attributes: list[str]
    missed_attributes: list[str]
    matched_options: dict[str, str]
    missed_options: dict[str, str]
    purchased_asin: str
    purchased_price: float
    price_upper: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_webshop_reward(
    purchased_product: dict[str, Any] | None,
    selected_options: dict[str, str],
    goal: dict[str, Any],
) -> WebShopRewardBreakdown:
    """计算标准 WebShop 标量奖励 r ∈ [0.0, 1.0] 与逐项归因明细。"""
    price_upper = goal.get("price_upper")
    price_upper_f = float(price_upper) if price_upper is not None else None
    goal_atts: list[str] = [str(a) for a in (goal.get("attributes") or [])]
    goal_opts: dict[str, str] = {
        str(k).lower(): str(v) for k, v in (goal.get("goal_options") or {}).items()
    }

    if purchased_product is None:
        return WebShopRewardBreakdown(
            reward=0.0,
            success=False,
            r_type=0.0,
            r_att=0.0,
            r_opt=0.0,
            r_price=0.0,
            matched_attributes=[],
            missed_attributes=goal_atts,
            matched_options={},
            missed_options=goal_opts,
            purchased_asin="",
            purchased_price=0.0,
            price_upper=price_upper_f,
        )

    r_type = get_type_reward(purchased_product, goal)

    # 1. 属性匹配（Attributes + Title + BulletPoints + Description）
    product_atts = [str(a) for a in (purchased_product.get("attributes") or [])]
    bullets = " ".join(str(b) for b in (purchased_product.get("bullet_points") or []))
    corpus_text = _normalize(
        " ".join(
            [
                str(purchased_product.get("name", "")),
                str(purchased_product.get("title", "")),
                str(purchased_product.get("description", "")),
                bullets,
                " ".join(product_atts),
            ]
        )
    )

    matched_atts: list[str] = []
    missed_atts: list[str] = []
    for att in goal_atts:
        if _fuzzy_match(att, corpus_text, product_atts):
            matched_atts.append(att)
        else:
            missed_atts.append(att)

    # 2. 规格选项匹配（购买前点击选中的 options，例如 color / size / style）
    norm_selected = {_normalize(k): _normalize(v) for k, v in (selected_options or {}).items()}
    norm_selected_vals = set(norm_selected.values())
    matched_opts: dict[str, str] = {}
    missed_opts: dict[str, str] = {}
    for ok, ov in goal_opts.items():
        nk = _normalize(ok)
        nv = _normalize(ov)
        if (nk in norm_selected and norm_selected[nk] == nv) or (nv in norm_selected_vals):
            matched_opts[ok] = ov
        else:
            missed_opts[ok] = ov

    # 3. 价格上限约束
    price = float(purchased_product.get("price", 0.0))
    if price_upper_f is None:
        r_price = 1.0
    else:
        r_price = 1.0 if price <= price_upper_f + 1e-6 else 0.0

    # 官方聚合公式
    denom = len(goal_atts) + len(goal_opts) + (1 if price_upper_f is not None else 0)
    if denom == 0:
        raw_score = 1.0
    else:
        num = len(matched_atts) + len(matched_opts) + (r_price if price_upper_f is not None else 0.0)
        raw_score = num / denom

    r_att = (len(matched_atts) / len(goal_atts)) if goal_atts else 1.0
    r_opt = (len(matched_opts) / len(goal_opts)) if goal_opts else 1.0
    final_reward = round(r_type * raw_score, 4)

    return WebShopRewardBreakdown(
        reward=final_reward,
        success=(final_reward >= 0.9999),
        r_type=round(r_type, 4),
        r_att=round(r_att, 4),
        r_opt=round(r_opt, 4),
        r_price=round(r_price, 4),
        matched_attributes=matched_atts,
        missed_attributes=missed_atts,
        matched_options=matched_opts,
        missed_options=missed_opts,
        purchased_asin=str(purchased_product.get("asin", "")),
        purchased_price=round(price, 2),
        price_upper=price_upper_f,
    )
