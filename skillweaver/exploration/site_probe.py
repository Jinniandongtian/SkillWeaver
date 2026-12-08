"""轻量级只读站点拓扑与表单探测模块（零 LLM 消耗）。

在自进化探索开始前，对目标站点执行受限深度/广度的只读 GET 浏览，提取每个代表性页面
真实存在的链接、表单（字段与提交按钮）以及表格列结构，避免任务提出器盲目脑补
站点根本不存在的功能（例如不存在的“新建订单/新建工单”入口）。
"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

from playwright.async_api import Page

# 安全黑名单：只读探测阶段绝不访问可能触发副作用或评测后门的路径
_BLOCKED_PATH_TOKENS = (
    "__admin",
    "logout",
    "signout",
    "sign_out",
    "delete",
    "remove",
    "reset",
    "destroy",
)

# 将常见动态实体编号（如 ORD-2026-001, SKU-1001, TKT-501, Amazon/WebShop ASIN B0WS01001, 纯数字/十六进制 ID）归一化为 <id>，
# 确保同一类详情页（如 10 个订单/商品详情页）只采样 1 个代表页，防止大站爬爆。
_DYNAMIC_SEGMENT_RE = re.compile(
    r"^(?:\d+|[A-Z]{2,6}-\d[\w-]*|(?=[A-Z0-9]*\d)[A-Z][A-Z0-9]{6,14}|[0-9a-fA-F]{8,})$"
)


def normalize_path_pattern(path: str) -> str:
    """将 URL 路径中的实体 ID 归一化，用于按页面模板去重。"""
    clean = path.strip("/")
    if not clean:
        return "/"
    parts = [
        "<id>" if _DYNAMIC_SEGMENT_RE.match(seg) else seg
        for seg in clean.split("/")
    ]
    return "/" + "/".join(parts)


def is_safe_same_origin_url(url: str, base_netloc: str) -> bool:
    """仅允许同源 http/https GET 链接，且排除敏感/副作用路径。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.netloc != base_netloc:
        return False
    lower_path = parsed.path.lower()
    if any(tok in lower_path for tok in _BLOCKED_PATH_TOKENS):
        return False
    return True


@dataclass
class PageCapability:
    url_path: str
    pattern: str
    title: str
    headings: list[str] = field(default_factory=list)
    forms: list[dict[str, Any]] = field(default_factory=list)
    table_headers: list[list[str]] = field(default_factory=list)
    sample_entities: list[str] = field(default_factory=list)


@dataclass
class SiteProbeResult:
    base_url: str
    pages: list[PageCapability] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "pages": [asdict(p) for p in self.pages],
        }

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2, ensure_ascii=False)

    def to_prompt_summary(self) -> str:
        """生成紧凑、可读的站点真实能力清单，注入任务提出器 Prompt。"""
        if not self.pages:
            return ""

        lines = [
            "Observed site pages and real interactive capabilities (from read-only site probe):",
            "IMPORTANT: ONLY propose skills backed by the real pages, tables, and forms listed below. "
            "Do NOT invent workflows or creation forms that do not appear below.",
        ]
        for page in self.pages:
            lines.append(f"\n- Page `{page.url_path}` (pattern `{page.pattern}`, title: {page.title!r})")
            if page.table_headers:
                for hdrs in page.table_headers[:2]:
                    lines.append(f"  * Table columns: {', '.join(hdrs)}")
            if page.sample_entities:
                lines.append(f"  * Sample visible records: {', '.join(page.sample_entities[:4])}")
            if page.forms:
                for form in page.forms:
                    method = form.get("method", "GET").upper()
                    action = form.get("action", "")
                    fields_desc = ", ".join(form.get("fields", [])) or "(no named inputs)"
                    buttons_desc = ", ".join(form.get("buttons", [])) or "(submit)"
                    lines.append(
                        f"  * Form [{method} {action}]: fields=[{fields_desc}] | buttons=[{buttons_desc}]"
                    )
            else:
                lines.append("  * Forms: none (navigation/read-only view)")
        return "\n".join(lines)


_EXTRACT_PAGE_JS = """
() => {
  const headings = Array.from(document.querySelectorAll('h1, h2, h3'))
    .map(el => (el.innerText || '').trim())
    .filter(Boolean)
    .slice(0, 8);

  const forms = Array.from(document.querySelectorAll('form')).map(form => {
    const method = (form.getAttribute('method') || 'GET').toUpperCase();
    const action = form.getAttribute('action') || window.location.pathname;
    const fields = [];
    for (const inp of form.querySelectorAll('input, select, textarea')) {
      const type = (inp.getAttribute('type') || inp.tagName.toLowerCase()).toLowerCase();
      if (type === 'hidden' || type === 'submit') continue;
      let label = inp.getAttribute('aria-label') || inp.getAttribute('placeholder') || '';
      if (!label && inp.id) {
        const lbl = form.querySelector(`label[for="${CSS.escape(inp.id)}"]`);
        if (lbl) label = (lbl.innerText || '').trim();
      }
      if (!label && inp.closest('label')) {
        label = (inp.closest('label').innerText || '').trim();
      }
      const name = inp.getAttribute('name') || '';
      const desc = label ? `${label} (${type}${name ? ':' + name : ''})` : `${name || type} (${type})`;
      if (inp.tagName.toLowerCase() === 'select') {
        const opts = Array.from(inp.options).map(o => o.value).slice(0, 8);
        fields.push(`${desc} options=[${opts.join('/')}]`);
      } else {
        fields.push(desc);
      }
    }
    const buttons = Array.from(form.querySelectorAll('button, input[type="submit"]'))
      .map(b => (b.innerText || b.getAttribute('value') || '').trim())
      .filter(Boolean);
    return { method, action, fields, buttons };
  });

  const tableHeaders = Array.from(document.querySelectorAll('table')).map(tbl =>
    Array.from(tbl.querySelectorAll('thead th, tr:first-child th'))
      .map(th => (th.innerText || '').trim())
      .filter(Boolean)
  ).filter(h => h.length > 0);

  const sampleEntities = Array.from(document.querySelectorAll('table tbody tr'))
    .slice(0, 4)
    .map(tr => {
      const cells = Array.from(tr.querySelectorAll('td')).slice(0, 3).map(td => (td.innerText || '').trim());
      return cells.filter(Boolean).join(' | ');
    })
    .filter(Boolean);

  const links = Array.from(document.querySelectorAll('a[href]'))
    .map(a => a.getAttribute('href') || '')
    .filter(Boolean);

  return {
    title: document.title || '',
    headings,
    forms,
    tableHeaders,
    sampleEntities,
    links,
  };
}
"""


async def probe_site_capabilities(
    page: Page,
    base_url: str,
    max_pages: int = 10,
    max_depth: int = 2,
    timeout_ms: int = 8000,
) -> SiteProbeResult:
    """对目标 Web 系统执行受限深度/页面数的只读 BFS 探测，完成后自动返回 base_url。"""
    parsed_base = urlparse(base_url)
    base_netloc = parsed_base.netloc
    start_url = base_url.rstrip("/") or base_url

    visited_patterns: set[str] = set()
    queue: deque[tuple[str, int]] = deque([(start_url, 0)])
    pages: list[PageCapability] = []

    try:
        while queue and len(pages) < max_pages:
            current_url, depth = queue.popleft()
            parsed_cur = urlparse(current_url)
            cur_path = parsed_cur.path or "/"
            pattern = normalize_path_pattern(cur_path)
            if pattern in visited_patterns:
                continue
            visited_patterns.add(pattern)

            try:
                await page.goto(current_url, wait_until="domcontentloaded", timeout=timeout_ms)
            except Exception:
                continue

            try:
                info = await page.evaluate(_EXTRACT_PAGE_JS)
            except Exception:
                continue

            pages.append(
                PageCapability(
                    url_path=cur_path,
                    pattern=pattern,
                    title=info.get("title", ""),
                    headings=info.get("headings", []),
                    forms=info.get("forms", []),
                    table_headers=info.get("tableHeaders", []),
                    sample_entities=info.get("sampleEntities", []),
                )
            )

            if depth < max_depth:
                for href in info.get("links", []):
                    abs_url = urljoin(current_url, href)
                    # 去掉 fragment 和 query，专注于页面路由结构
                    p_abs = urlparse(abs_url)
                    clean_url = f"{p_abs.scheme}://{p_abs.netloc}{p_abs.path or '/'}"
                    if not is_safe_same_origin_url(clean_url, base_netloc):
                        continue
                    next_pattern = normalize_path_pattern(p_abs.path or "/")
                    if next_pattern not in visited_patterns:
                        queue.append((clean_url, depth + 1))
    finally:
        # 无论探测是否中途异常，都必须回到首页，确保后续 iter_0 初始状态干净
        try:
            await page.goto(base_url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception:
            pass

    return SiteProbeResult(base_url=base_url, pages=pages)
