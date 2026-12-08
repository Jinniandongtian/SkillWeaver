"""WebShop 核心搜索引擎、会话状态机与高速多轮 Gym/RL 文本环境。

同一套引擎同时驱动两种运行模式：
  1. Playwright 真实浏览器模式（由 `benchmarks/webshop_server.py` 渲染标准 HTML SSR 页面）；
  2. 内存高速文本环境模式 `WebShopTextEnv`（供 Phase 5 Agentic RL 并发采样 GRPO/GiGPO 轨迹，
     严格对齐 Princeton WebShop 的 `search[...]` 与 `click[...]` 动作空间，单秒可跑千步）。
"""

from __future__ import annotations

from uuid import uuid4
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from benchmarks.webshop_data import load_webshop_dataset
from benchmarks.webshop_reward import WebShopRewardBreakdown, compute_webshop_reward
from skillweaver.retrieval.bm25 import CodeAwareBM25


@dataclass
class WebShopSession:
    session_id: str
    goal: dict[str, Any]
    page_type: str = "search"  # "search" | "results" | "item" | "done"
    query: str = ""
    page_num: int = 1
    current_asin: str = ""
    current_tab: str = "overview"  # "overview" | "description" | "features"
    selected_options: dict[str, str] = field(default_factory=dict)
    purchased_asin: str = ""
    reward_breakdown: WebShopRewardBreakdown | None = None
    step_count: int = 0
    history: list[str] = field(default_factory=list)


class WebShopEngine:
    """WebShop 无状态目录索引 + 会话状态管理引擎。"""

    def __init__(self, data_dir: Path | str | None = None, page_size: int = 10) -> None:
        self.products, self.goals, self.dataset_source = load_webshop_dataset(data_dir)
        self.page_size = page_size
        self.products_by_asin: dict[str, dict[str, Any]] = {p["asin"]: p for p in self.products}
        self.goals_by_id: dict[str, dict[str, Any]] = {g["task_id"]: g for g in self.goals}

        # 复用手写 CodeAwareBM25 构建毫秒级全库检索引擎（零 Java / Pyserini 编译依赖）
        docs = [
            " ".join(
                [
                    p["title"],
                    p["category"],
                    p["product_category"],
                    " ".join(p.get("attributes") or []),
                    " ".join(p.get("bullet_points") or []),
                    p.get("description", ""),
                    " ".join(
                        f"{k} {' '.join(vs)}" for k, vs in (p.get("options") or {}).items()
                    ),
                ]
            )
            for p in self.products
        ]
        self._bm25 = CodeAwareBM25().fit(docs)
        self.sessions: dict[str, WebShopSession] = {}

    def get_tasks(self, split: str = "all") -> list[dict[str, Any]]:
        if split == "all":
            return list(self.goals)
        return [g for g in self.goals if g.get("split") == split]

    def reset_session(self, session_id: str = "default", task_id: str | None = None) -> WebShopSession:
        if task_id and task_id in self.goals_by_id:
            goal = self.goals_by_id[task_id]
        else:
            goal = self.goals[0]
        sess = WebShopSession(session_id=session_id, goal=goal)
        self.sessions[session_id] = sess
        return sess

    def get_session(self, session_id: str = "default") -> WebShopSession:
        if session_id not in self.sessions:
            return self.reset_session(session_id)
        return self.sessions[session_id]

    def search(self, query: str, page: int = 1, top_k: int = 50) -> tuple[list[dict[str, Any]], int, int]:
        """按 BM25 检索商品并返回分页切片 `(page_items, total_count, total_pages)`。"""
        q = (query or "").strip()
        if not q:
            ranked = self.products[:top_k]
        else:
            scores = self._bm25.score_all(q)
            ranked_indices = sorted(
                (i for i, sc in enumerate(scores) if sc > 0),
                key=lambda i: scores[i],
                reverse=True,
            )[:top_k]
            ranked = [self.products[i] for i in ranked_indices]
            # 若查询词极偏门导致 BM25 命中不足，补齐部分商品防止空页
            if not ranked:
                ranked = self.products[:top_k]

        total = len(ranked)
        total_pages = max(1, (total + self.page_size - 1) // self.page_size)
        page_clamped = max(1, min(page, total_pages))
        start = (page_clamped - 1) * self.page_size
        end = start + self.page_size
        return ranked[start:end], total, total_pages

    def select_option(self, session_id: str, opt_key: str, opt_val: str) -> WebShopSession:
        sess = self.get_session(session_id)
        sess.selected_options[opt_key.lower()] = opt_val
        sess.step_count += 1
        sess.history.append(f"select[{opt_key}={opt_val}]")
        return sess

    def buy_now(self, session_id: str, asin: str) -> WebShopRewardBreakdown:
        sess = self.get_session(session_id)
        prod = self.products_by_asin.get(asin)
        breakdown = compute_webshop_reward(prod, sess.selected_options, sess.goal)
        sess.page_type = "done"
        sess.current_asin = asin
        sess.purchased_asin = asin
        sess.reward_breakdown = breakdown
        sess.step_count += 1
        sess.history.append(f"buy[{asin}] -> r={breakdown.reward}")
        return breakdown


_ACTION_RE = re.compile(r"^\s*(search|click)\[(.+)\]\s*$", re.IGNORECASE)


class WebShopTextEnv:
    """高速纯内存多轮 WebShop 环境（严格对齐 Princeton WebShop 文本动作空间，专供 Phase 5 Agentic RL）。

    动作协议：
      - `search[<keywords>]`：在搜索首页提交查询；
      - `click[<asin>]`：点击结果页某个商品 ASIN；
      - `click[next >]` / `click[< prev]` / `click[back to search]`：翻页与回退；
      - `click[description]` / `click[features]`：查看商品详情页签；
      - `click[<option_value>]`：选中规格按钮（如 `click[navy blue]`, `click[10]`）；
      - `click[buy now]`：下单结算，立刻返回官方连续奖励 `r ∈ [0.0, 1.0]` 与 `done=True`。
    """

    def __init__(self, engine: WebShopEngine | None = None, max_steps: int = 15) -> None:
        self.engine = engine or WebShopEngine()
        self.max_steps = max_steps
        self.session_id = uuid4().hex
        self.session: WebShopSession = self.engine.reset_session(self.session_id)

    def reset(self, task_id: str | None = None) -> tuple[str, dict[str, Any]]:
        self.session = self.engine.reset_session(self.session_id, task_id=task_id)
        return self.render_observation(), {"task_id": self.session.goal["task_id"]}

    def render_observation(self) -> str:
        s = self.session
        header = f"Instruction: {s.goal['instruction_text']}\n"

        if s.page_type == "search":
            return header + "[Page: Search Home]\nAvailable actions: search[<keywords>]"

        if s.page_type == "results":
            items, total, total_pages = self.engine.search(s.query, page=s.page_num)
            lines = [
                header + f"[Page: Search Results for '{s.query}' | Page {s.page_num}/{total_pages} | Total {total}]",
                "Buttons: [Back to Search]"
                + (" [< Prev]" if s.page_num > 1 else "")
                + (" [Next >]" if s.page_num < total_pages else ""),
            ]
            for it in items:
                lines.append(f"- [{it['asin']}] {it['title']} | ${it['price']:.2f}")
            return "\n".join(lines)

        if s.page_type == "item":
            prod = self.engine.products_by_asin.get(s.current_asin)
            if not prod:
                return header + "[Error: Product not found]"
            lines = [
                header + f"[Page: Product Detail | ASIN: {prod['asin']}]",
                f"Title: {prod['title']}",
                f"Price: ${prod['price']:.2f} | Rating: {prod.get('rating', 4.5)}/5.0",
                "Navigation: [Back to Search] [< Prev] [Description] [Features] [Buy Now]",
            ]
            for ok, ovals in (prod.get("options") or {}).items():
                chosen = s.selected_options.get(ok.lower())
                opts_str = " ".join(
                    f"[{v}*]" if chosen and chosen.lower() == v.lower() else f"[{v}]"
                    for v in ovals
                )
                lines.append(f"Option {ok}: {opts_str}")
            if s.current_tab == "description":
                lines.append(f"Description: {prod.get('description', '')}")
            elif s.current_tab == "features":
                lines.append("Features:\n" + "\n".join(f"  * {b}" for b in (prod.get("bullet_points") or [])))
            return "\n".join(lines)

        rb = s.reward_breakdown
        return (
            header
            + f"[Page: Order Completed | ASIN: {s.purchased_asin} | Reward: {rb.reward if rb else 0.0}]"
        )

    def step(self, action: str) -> tuple[str, float, bool, dict[str, Any]]:
        s = self.session
        if s.page_type == "done":
            return self.render_observation(), 0.0, True, {"already_done": True}

        s.step_count += 1
        m = _ACTION_RE.match(action or "")
        if not m:
            done = s.step_count >= self.max_steps
            return (
                self.render_observation() + "\n[Invalid action format. Use search[...] or click[...].]",
                0.0,
                done,
                {"invalid_action": True},
            )

        act_type = m.group(1).lower()
        arg = m.group(2).strip()
        arg_low = arg.lower()

        if act_type == "search":
            s.page_type = "results"
            s.query = arg
            s.page_num = 1
            s.current_asin = ""
            s.selected_options = {}
            s.current_tab = "overview"
        elif act_type == "click":
            if arg_low == "back to search":
                s.page_type = "search"
                s.current_asin = ""
                s.selected_options = {}
            elif arg_low in ("< prev", "prev") and s.page_type == "results":
                s.page_num = max(1, s.page_num - 1)
            elif arg_low in ("< prev", "prev") and s.page_type == "item":
                s.page_type = "results"
                s.current_asin = ""
                s.selected_options = {}
            elif arg_low in ("next >", "next") and s.page_type == "results":
                _, _, total_pages = self.engine.search(s.query, page=s.page_num)
                s.page_num = min(total_pages, s.page_num + 1)
            elif s.page_type == "results" and arg.upper() in {
                item["asin"] for item in self.engine.search(s.query, page=s.page_num)[0]
            }:
                s.page_type = "item"
                s.current_asin = arg.upper()
                s.selected_options = {}
                s.current_tab = "overview"
            elif s.page_type == "item":
                if arg_low == "description":
                    s.current_tab = "description"
                elif arg_low == "features":
                    s.current_tab = "features"
                elif arg_low == "buy now":
                    rb = self.engine.buy_now(self.session_id, s.current_asin)
                    return (
                        self.render_observation(),
                        rb.reward,
                        True,
                        {"reward_breakdown": rb.to_dict(), "success": rb.success},
                    )
                else:
                    prod = self.engine.products_by_asin.get(s.current_asin) or {}
                    matched = False
                    for ok, ovals in (prod.get("options") or {}).items():
                        for v in ovals:
                            if v.lower() == arg_low:
                                s.selected_options[ok.lower()] = v
                                matched = True
                                break
                        if matched:
                            break
                    if not matched:
                        done = s.step_count >= self.max_steps
                        return (
                            self.render_observation() + f"\n[Unknown clickable element: {arg!r}]",
                            0.0,
                            done,
                            {"invalid_action": True},
                        )

            else:
                return self.render_observation(), 0.0, s.step_count >= self.max_steps, {"invalid_action": True}

        done = s.step_count >= self.max_steps
        return self.render_observation(), 0.0, done, {"step": s.step_count}
