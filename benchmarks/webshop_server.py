"""WebShop 标准 HTML SSR 本地靶场服务（FastAPI，默认端口 8003）。

严格还原 Princeton WebShop（NeurIPS 2022）网页交互结构：
  - `/`：搜索首页（带顶部 Shopping Instruction 提示条、Search 输入框与 Search 按钮）
  - `/search_results`：分页商品列表（10 条/页、ASIN 链接、价格、`< Prev`、`Next >`、`Back to Search`）
  - `/item/{asin}`：商品详情页（Title、Price、可点击的规格选项按钮组、`Description`/`Features` 页签、`Buy Now`）
  - `/done`：购买完成回执页（展示购买 ASIN、已选规格、价格与官方连续奖励分）

启动命令（在 SkillWeaver 目录下）：
  .venv/bin/uvicorn benchmarks.webshop_server:app --host 127.0.0.1 --port 8003
"""

from __future__ import annotations

import html
from contextvars import ContextVar
from uuid import uuid4
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from benchmarks.webshop_env import WebShopEngine

engine = WebShopEngine()
session_id: ContextVar[str] = ContextVar("webshop_session")

app = FastAPI(title="WebShop Benchmark Server (SkillWeaver)")


@app.middleware("http")
async def bind_session(request: Request, call_next):
    cookie = request.cookies.get("webshop_session")
    current = cookie or uuid4().hex
    token = session_id.set(current)
    try:
        response = await call_next(request)
        if not cookie:
            response.set_cookie("webshop_session", current, httponly=True, samesite="lax")
        return response
    finally:
        session_id.reset(token)


def _render(title: str, body: str) -> HTMLResponse:
    sess = engine.get_session(session_id.get())
    inst = html.escape(sess.goal["instruction_text"])
    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>{html.escape(title)} - WebShop</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }}
    header {{ background: #111827; color: #fff; padding: 14px 24px; display: flex; align-items: center; justify-content: space-between; }}
    header a {{ color: #93c5fd; text-decoration: none; font-weight: 600; }}
    .inst-bar {{ background: #eff6ff; border-bottom: 1px solid #bfdbfe; padding: 12px 24px; font-size: 15px; }}
    main {{ max-width: 1040px; margin: 20px auto; padding: 0 18px 40px; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; margin-bottom: 14px; }}
    .search-row {{ display: flex; gap: 10px; }}
    .search-row input {{ flex: 1; padding: 10px 12px; font-size: 15px; border: 1px solid #cbd5e1; border-radius: 6px; }}
    button, .btn-link {{ display: inline-block; background: #2563eb; color: #fff; border: none; border-radius: 6px; padding: 8px 14px; font-size: 14px; font-weight: 600; cursor: pointer; text-decoration: none; }}
    .btn-secondary {{ background: #e2e8f0; color: #0f172a; }}
    .btn-buy {{ background: #16a34a; font-size: 16px; padding: 10px 22px; }}
    .opt-btn {{ background: #f1f5f9; color: #0f172a; border: 1px solid #cbd5e1; margin: 4px 6px 4px 0; }}
    .opt-btn.selected {{ background: #1d4ed8; color: #fff; border-color: #1d4ed8; }}
    .item-row {{ border-bottom: 1px solid #e2e8f0; padding: 12px 0; display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }}
    .price {{ font-weight: 700; color: #b91c1c; font-size: 16px; white-space: nowrap; }}
    .tabs {{ display: flex; gap: 8px; margin: 12px 0; }}
    .muted {{ color: #64748b; font-size: 13px; }}
  </style>
</head>
<body>
  <header>
    <div><strong>WebShop</strong> <span class="muted" style="color:#94a3b8;">({html.escape(engine.dataset_source)})</span></div>
    <nav><a href="/">Back to Search</a></nav>
  </header>
  <div class="inst-bar" role="region" aria-label="Shopping Instruction">
    <strong>Instruction:</strong> {inst}
  </div>
  <main>
    {body}
  </main>
</body>
</html>"""
    return HTMLResponse(content=page_html)


@app.get("/", response_class=HTMLResponse)
def search_home():
    sess = engine.get_session(session_id.get())
    sess.page_type = "search"
    # 动态从当前加载的商品库提取 6 个真实热门查询词（自动适配官方 Princeton 1,000 商品库与内置库）
    sample_queries: list[str] = []
    seen_q: set[str] = set()
    for p in engine.products:
        q_cand = str(p.get("query") or p.get("product_category") or "").strip()
        if q_cand and len(q_cand) <= 32 and q_cand.lower() not in seen_q:
            seen_q.add(q_cand.lower())
            sample_queries.append(q_cand)
        if len(sample_queries) >= 6:
            break
    browse_links = " · ".join(
        f'<a href="/search_results?q={quote_plus(q)}">{html.escape(q.title())}</a>'
        for q in sample_queries
    )
    body = f"""
    <div class="card">
      <h1>WebShop Product Search</h1>
      <form class="search-row" method="get" action="/search_results">
        <input id="search_input" type="text" name="q" aria-label="Search" placeholder="Search for products (e.g., waterproof running shoes)" required />
        <button type="submit">Search</button>
      </form>
      <div class="muted" style="margin-top:12px;">
        Browse Categories: {browse_links}
      </div>
      <p class="muted" style="margin-top:10px;">Tip: Inspect product Features/Description and select all required options (size, color, flavor, etc.) before clicking Buy Now.</p>
    </div>
    """
    return _render("Search", body)


@app.get("/search_results", response_class=HTMLResponse)
def search_results(q: str = Query(default=""), page: int = Query(default=1, ge=1)):
    sess = engine.get_session(session_id.get())
    sess.page_type = "results"
    sess.query = q
    sess.page_num = page
    items, total, total_pages = engine.search(q, page=page)

    rows_html = "".join(
        f"""
        <div class="item-row" data-asin="{html.escape(it['asin'])}">
          <div>
            <div><a href="/item/{html.escape(it['asin'])}?q={quote_plus(q)}&page={page}">{html.escape(it['asin'])}</a> — <strong>{html.escape(it['title'])}</strong></div>
            <div class="muted">Category: {html.escape(it['product_category'])} | Rating: {it.get('rating', 4.5)}/5.0</div>
          </div>
          <div class="price">${it['price']:.2f}</div>
        </div>
        """
        for it in items
    )

    prev_link = (
        f'<a class="btn-link btn-secondary" href="/search_results?q={quote_plus(q)}&page={page-1}">&lt; Prev</a>'
        if page > 1
        else ""
    )
    next_link = (
        f'<a class="btn-link btn-secondary" href="/search_results?q={quote_plus(q)}&page={page+1}">Next &gt;</a>'
        if page < total_pages
        else ""
    )

    body = f"""
    <div class="card">
      <form class="search-row" method="get" action="/search_results" style="margin-bottom:12px;">
        <input id="search_input" type="text" name="q" aria-label="Search" value="{html.escape(q)}" placeholder="Search products..." />
        <button type="submit">Search</button>
      </form>
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
        <div><strong>Page {page} of {total_pages}</strong> ({total} results for "{html.escape(q)}")</div>
        <div style="display:flex; gap:8px;">
          <a class="btn-link btn-secondary" href="/">Back to Search</a>
          {prev_link}
          {next_link}
        </div>
      </div>
      {rows_html or '<p class="muted">No products found.</p>'}
    </div>
    """
    return _render(f"Results: {q}", body)


@app.get("/item/{asin}", response_class=HTMLResponse)
def item_page(
    asin: str,
    q: str = Query(default=""),
    page: int = Query(default=1),
    tab: str = Query(default="overview"),
):
    sess = engine.get_session(session_id.get())
    prod = engine.products_by_asin.get(asin)
    if not prod:
        return _render("Not Found", "<div class='card'>Product not found. <a href='/'>Back to Search</a></div>")

    if sess.current_asin != asin:
        sess.current_asin = asin
        sess.selected_options = {}
    sess.page_type = "item"
    sess.current_tab = tab

    # 渲染规格选项按钮组（每个选项按钮点击后提交到 /item/{asin}/select）
    opts_blocks = []
    for ok, ovals in (prod.get("options") or {}).items():
        chosen = sess.selected_options.get(ok.lower(), "")
        btns = "".join(
            f"""<form method="post" action="/item/{html.escape(asin)}/select" style="display:inline;">
                <input type="hidden" name="opt_key" value="{html.escape(ok)}" />
                <input type="hidden" name="opt_val" value="{html.escape(v)}" />
                <input type="hidden" name="q" value="{html.escape(q)}" />
                <input type="hidden" name="page" value="{page}" />
                <input type="hidden" name="tab" value="{html.escape(tab)}" />
                <button type="submit" class="opt-btn {'selected' if chosen.lower() == v.lower() else ''}" aria-pressed="{'true' if chosen.lower() == v.lower() else 'false'}">{html.escape(v)}</button>
            </form>"""
            for v in ovals
        )
        opts_blocks.append(
            f'<div role="group" aria-label="{html.escape(ok.title())}" style="margin-bottom:10px;">'
            f'<strong>{html.escape(ok.title())}:</strong> '
            f'<span class="muted">(selected: {html.escape(chosen or "none")})</span><div>{btns}</div></div>'
        )

    tab_content = ""
    if tab == "description":
        tab_content = f'<div class="card"><h3>Description</h3><p>{html.escape(prod.get("description", ""))}</p></div>'
    elif tab == "features":
        bullets_html = "".join(f"<li>{html.escape(b)}</li>" for b in (prod.get("bullet_points") or []))
        tab_content = f'<div class="card"><h3>Features</h3><ul>{bullets_html}</ul></div>'
    else:
        tab_content = '<p class="muted">Click "Features" or "Description" above to inspect detailed product attributes.</p>'

    back_results = f"/search_results?q={quote_plus(q)}&page={page}" if q else "/"
    selected_summary = ", ".join(f"{k}={v}" for k, v in sess.selected_options.items()) or "none"

    body = f"""
    <div style="display:flex; gap:8px; margin-bottom:12px;">
      <a class="btn-link btn-secondary" href="/">Back to Search</a>
      <a class="btn-link btn-secondary" href="{back_results}">&lt; Prev</a>
    </div>
    <div class="card">
      <div class="muted">ASIN: {html.escape(prod['asin'])} | Category: {html.escape(prod['product_category'])} | Rating: {prod.get('rating', 4.5)}/5.0</div>
      <h1 style="margin:6px 0 8px; font-size:20px;">{html.escape(prod['title'])}</h1>
      <div class="price" style="font-size:22px; margin-bottom:14px;">Price: ${prod['price']:.2f}</div>
      {''.join(opts_blocks)}
      <div class="muted" style="margin:8px 0;">Currently selected options: <strong>{html.escape(selected_summary)}</strong></div>
      <div class="tabs">
        <a class="btn-link btn-secondary" href="/item/{html.escape(asin)}?q={quote_plus(q)}&page={page}&tab=features">Features</a>
        <a class="btn-link btn-secondary" href="/item/{html.escape(asin)}?q={quote_plus(q)}&page={page}&tab=description">Description</a>
      </div>
      {tab_content}
      <form method="post" action="/item/{html.escape(asin)}/buy" style="margin-top:16px;">
        <button type="submit" class="btn-buy">Buy Now</button>
      </form>
    </div>
    """
    return _render(prod["title"], body)


@app.post("/item/{asin}/select")
def item_select_option(
    asin: str,
    opt_key: str = Form(...),
    opt_val: str = Form(...),
    q: str = Form(default=""),
    page: int = Form(default=1),
    tab: str = Form(default="overview"),
):
    engine.select_option(session_id.get(), opt_key, opt_val)
    return RedirectResponse(
        url=f"/item/{asin}?q={quote_plus(q)}&page={page}&tab={tab}",
        status_code=303,
    )


@app.post("/item/{asin}/buy")
def item_buy_now(asin: str):
    engine.buy_now(session_id.get(), asin)
    return RedirectResponse(url="/done", status_code=303)


@app.get("/done", response_class=HTMLResponse)
def order_done():
    sess = engine.get_session(session_id.get())
    rb = sess.reward_breakdown
    if rb is None:
        return _render("Order Done", "<div class='card'>No purchase recorded yet. <a href='/'>Back to Search</a></div>")
    body = f"""
    <div class="card">
      <h1>Thank you for shopping with us!</h1>
      <p><strong>Purchased ASIN:</strong> {html.escape(rb.purchased_asin)} | <strong>Price:</strong> ${rb.purchased_price:.2f}</p>
      <p><strong>Selected Options:</strong> {html.escape(str(sess.selected_options))}</p>
      <p><strong>Official WebShop Reward:</strong> {rb.reward:.4f} (Full Success: {rb.success})</p>
      <a class="btn-link btn-secondary" href="/">Back to Search</a>
    </div>
    """
    return _render("Thank You", body)


# ==============================================================================
# Hidden evaluation & reset endpoints (Hard Verifier for eval_webshop.py)
# ==============================================================================
@app.get("/__webshop/tasks")
def admin_tasks(split: str = Query(default="test")):
    return JSONResponse(
        {
            "dataset_source": engine.dataset_source,
            "total_products": len(engine.products),
            "tasks": engine.get_tasks(split=split),
        }
    )


@app.post("/__webshop/session/reset")
def admin_reset_session(task_id: str = Query(default="")):
    sess = engine.reset_session(session_id.get(), task_id=task_id or None)
    return JSONResponse(
        {
            "status": "reset_ok",
            "task_id": sess.goal["task_id"],
            "instruction": sess.goal["instruction_text"],
        }
    )


@app.get("/__webshop/session/state")
def admin_session_state():
    sess = engine.get_session(session_id.get())
    return JSONResponse(
        {
            "dataset_source": engine.dataset_source,
            "task_id": sess.goal["task_id"],
            "page_type": sess.page_type,
            "purchased_asin": sess.purchased_asin,
            "selected_options": sess.selected_options,
            "reward_breakdown": sess.reward_breakdown.to_dict() if sess.reward_breakdown else None,
        }
    )
