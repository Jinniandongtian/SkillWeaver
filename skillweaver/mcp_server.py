"""Legacy-Web-to-MCP 自愈网关（Model Context Protocol JSON-RPC 2.0 Server）。

核心理念：
  把无 API 的企业内部 Web 系统，经由 SkillWeaver 自进化沉淀出的 `Verified` Python Skill，
  自动编译并暴露为标准 MCP Server Tools（支持 stdio 与 HTTP JSON-RPC 2.0 两种传输模式），
  让任意 MCP 客户端（Claude Desktop / Cursor / Antigravity / 企业编排器）直接以标准
  `tools/list` + `tools/call` 调用遗留 Web 系统！

每次 `tools/call` 调用均内置完整生产级 Harness：
  1. Pydantic v2 Schema 强校验（拦截缺参/错类型/越界值）；
  2. Safety Policy Gate（`audit` / `dry_run` / `strict` 风险分级与高危拦截）；
  3. 真实 Playwright 确定性执行 + Stagehand 单步自愈 + 0-Token AST 热修（UI 改版时对调用方透明自愈，
     自动将三态库升级至新 `Verified` 版本并热更新 MCP 工具元数据！）。

启动示例（在 SkillWeaver 目录下）：
  # 1. MCP stdio 模式（直接接入 Claude Desktop / Cursor / Antigravity）
  .venv/bin/python -m skillweaver.mcp_server \
    --store-dir logs/explore_mock_ops_v4/skill_store \
    --base-url http://127.0.0.1:8000 \
    --transport stdio

  # 2. MCP HTTP JSON-RPC 模式（POST http://127.0.0.1:8002/mcp）
  .venv/bin/python -m skillweaver.mcp_server \
    --store-dir logs/explore_mock_ops_v4/skill_store \
    --base-url http://127.0.0.1:8000 \
    --transport http --port 8002
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from skillweaver.evolution.replay_gate import is_explicit_failure_receipt
from skillweaver.evolution.self_healer import ProductionSelfHealer
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.execution.safety_gate import SafetyPolicy, classify_skill_risk, evaluate_safety_policy
from skillweaver.execution.schema_guard import build_skill_json_schema, validate_skill_arguments
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase, load_knowledge_base

MCP_PROTOCOL_VERSION = "2024-11-05"
SkillCallExecutor = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _extract_docstring(source: str) -> str:
    try:
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                return (ast.get_docstring(node) or "").strip()
    except SyntaxError:
        pass
    return ""


class SkillWeaverMCPGateway:
    """将 Verified Web 技能库实时编译为标准 MCP JSON-RPC 2.0 服务的网关内核。"""

    def __init__(
        self,
        store: VersionedSkillStore,
        knowledge_base: KnowledgeBase | None = None,
        base_url: str = "http://127.0.0.1:8000",
        safety_policy: SafetyPolicy = "strict",
        allow_recovery: bool = True,
        enable_self_heal: bool = True,
        store_dir: str | None = None,
        recovery_lm_name: str | None = None,
        executor: SkillCallExecutor | None = None,
    ) -> None:
        self.store = store
        self.base_url = base_url.rstrip("/")
        self.safety_policy: SafetyPolicy = safety_policy
        self.allow_recovery = allow_recovery
        self.enable_self_heal = enable_self_heal
        self.store_dir = store_dir
        self.recovery_lm_name = recovery_lm_name or os.getenv("DEFAULT_LM_NAME", "deepseek-flash")
        self._custom_executor = executor

        verified_code = store.export_code(include_drafts=False)
        self.knowledge_base = knowledge_base or KnowledgeBase(code=verified_code)
        if not self.knowledge_base.code.strip() and verified_code.strip():
            self.knowledge_base.code = verified_code

        for name in store.records:
            version = store.get_active_verified(name)
            if version is not None:
                self.knowledge_base.metadata["functions"].setdefault(name, {
                    "version": version.version, "test_count": 1,
                    "references": [version.reference], "events": [],
                })

        self.self_healer = (
            ProductionSelfHealer(
                knowledge_base=self.knowledge_base,
                versioned_store=self.store,
                store_dir=self.store_dir,
                enforce_quality_gates=True,
            )
            if enable_self_heal
            else None
        )
        self.call_audit_log: list[dict[str, Any]] = []

    @classmethod
    def from_paths(
        cls,
        store_dir: str | None = None,
        kb_prefix: str | None = None,
        **kwargs: Any,
    ) -> "SkillWeaverMCPGateway":
        """支持从三态版本库目录（skill_store/）或当前格式 kb_prefix 加载。"""
        if store_dir and (Path(store_dir) / "registry.json").exists():
            store = VersionedSkillStore.load(store_dir)
            kb = KnowledgeBase(code=store.export_code(include_drafts=False))
            return cls(store=store, knowledge_base=kb, store_dir=store_dir, **kwargs)

        if kb_prefix:
            kb = load_knowledge_base(kb_prefix)
            store = VersionedSkillStore()
            store.import_knowledge_base(kb.code, kb.metadata)
            return cls(store=store, knowledge_base=kb, store_dir=store_dir, **kwargs)

        raise ValueError("Must specify either a valid `store_dir` (with registry.json) or `kb_prefix`.")

    def list_tools(self) -> list[dict[str, Any]]:
        """将三态库中全部 Verified 技能动态编译为标准 MCP Tool 定义列表。"""
        tools: list[dict[str, Any]] = []
        for sname in sorted(self.store.records.keys()):
            active = self.store.get_active_verified(sname)
            if active is None:
                continue  # 严格隔离：绝不把 Draft 或 Deprecated 暴露给外部 MCP 客户端！
            doc = _extract_docstring(active.source)
            first_line = doc.splitlines()[0] if doc else f"Execute verified web skill `{sname}`."
            schema = build_skill_json_schema(active.source)
            risk_level, _ = classify_skill_risk(sname, docstring=doc, kwargs={})
            tools.append(
                {
                    "name": sname,
                    "description": f"{first_line} [SkillWeaver Verified v{active.version} | risk={risk_level}]",
                    "inputSchema": schema,
                    "annotations": {
                        "title": f"{sname} (v{active.version})",
                        "readOnlyHint": risk_level == "read_only",
                        "destructiveHint": risk_level == "high_risk_write",
                        "idempotentHint": risk_level == "read_only",
                        "openWorldHint": False,
                    },
                }
            )
        return tools

    async def _default_playwright_execute(
        self, skill_name: str, validated_args: dict[str, Any]
    ) -> dict[str, Any]:
        """在真实无头 Playwright 浏览器中执行目标技能（带 Stagehand 自愈拦截）。"""
        from playwright.async_api import async_playwright

        from skillweaver.agent import codegen_do
        from skillweaver.environment import make_browser
        from skillweaver.environment.patches import apply_patches
        from skillweaver.lm import LM

        apply_patches()
        kwargs_repr = ", ".join(f"{k}={repr(v)}" for k, v in validated_args.items())
        call_expr = f"{skill_name}(page, {kwargs_repr})" if kwargs_repr else f"{skill_name}(page)"
        code = (
            "async def act(page):\n"
            f"    receipt = await {call_expr}\n"
            "    print(receipt)\n"
            "    return receipt\n"
        )
        recovery_lm = LM(self.recovery_lm_name) if self.allow_recovery else None

        with tempfile.TemporaryDirectory(prefix="sw_mcp_") as tmp_dir:
            async with async_playwright() as p:
                browser = await make_browser(p, self.base_url, headless=True)
                try:
                    exec_res = await codegen_do(
                        browser=browser,
                        knowledge_base=self.knowledge_base,
                        code=code,
                        filename=os.path.join(tmp_dir, "mcp_call.py"),
                        disabled_function_names=[],
                        allow_recovery=self.allow_recovery,
                        recovery_lm=recovery_lm,
                        as_reference_only=False,
                        safety_policy=self.safety_policy,
                    )
                finally:
                    await browser.close()
        if recovery_lm is not None:
            try:
                await recovery_lm.client.close()
            except Exception:
                pass
        return exec_res

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """处理标准 MCP `tools/call` 请求（Schema 校验 → 安全门控 → 执行与透明自愈热修）。"""
        active = self.store.get_active_verified(name)
        if active is None:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"error": f"Verified skill '{name}' not found in MCP registry."},
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }

        # 1. Pydantic v2 参数强校验
        val = validate_skill_arguments(active.source, arguments or {})
        if not val.valid:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "error": "Pydantic parameter validation failed",
                                "validation_errors": val.errors,
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }

        # 2. 安全策略门控
        doc = _extract_docstring(active.source)
        safety = evaluate_safety_policy(
            skill_name=name,
            docstring=doc,
            kwargs=val.validated_args,
            policy=self.safety_policy,
        )
        if not safety.allowed:
            self.call_audit_log.append(
                {"tool": name, "args": val.validated_args, "safety": safety.to_dict(), "status": "blocked"}
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "error": f"Blocked by SafetyGate ({safety.action})",
                                "risk_level": safety.risk_level,
                                "reasons": safety.reasons,
                                "preview_args": val.validated_args,
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
                "_meta": {"safety_decision": safety.to_dict()},
            }

        # 3. 执行目标 Web 技能（支持自定义注入执行器或真实 Playwright）
        executor = self._custom_executor or self._default_playwright_execute
        exec_res = await executor(name, val.validated_args)

        # 4. 透明生产期自愈：若运行期触发了 Locator Recovery，立即 0-Token AST 热修升级三态库！
        hotfix_dicts: list[dict[str, Any]] = []
        recovs = exec_res.get("recovery_results") or []
        if self.self_healer is not None and recovs:
            hfs = self.self_healer.apply_recoveries(
                recovs, task_id=f"mcp:{name}", step=0
            )
            hotfix_dicts = [h.to_dict() for h in hfs]

        exc = exec_res.get("exception")
        if exc is None and is_explicit_failure_receipt(exec_res.get("output")):
            exc = {"type": "SkillFailure", "args": [str(exec_res["output"])]}
        latest_active = self.store.get_active_verified(name)
        latest_ver = latest_active.version if latest_active else active.version

        self.call_audit_log.append(
            {
                "tool": name,
                "version_used": active.version,
                "version_after": latest_ver,
                "safety": safety.to_dict(),
                "hotfixes": hotfix_dicts,
                "status": "error" if exc else "ok",
            }
        )

        if exc is not None:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "error": f"{exc.get('type')}: {(exc.get('args') or [''])[0]}",
                                "hotfixes": hotfix_dicts,
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
                "_meta": {"skill_version": latest_ver, "hotfixes": hotfix_dicts},
            }

        payload = {
            "ok": True,
            "skill": name,
            "skill_version": latest_ver,
            "receipt": exec_res.get("output"),
            "self_healed": any(h.get("applied") for h in hotfix_dicts),
            "hotfixes": hotfix_dicts,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": False,
            "_meta": {
                "skill_version": latest_ver,
                "risk_level": safety.risk_level,
                "self_healed": payload["self_healed"],
            },
        }

    async def handle_jsonrpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """标准 MCP JSON-RPC 2.0 报文路由器（同时服务 stdio 与 HTTP 传输层）。"""
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        # JSON-RPC Notification（无 id）不返回响应体
        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {
                        "name": "skillweaver-legacy-web-mcp",
                        "version": "1.0.0",
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.list_tools()},
            }

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            res = await self.call_tool(tool_name, tool_args)
            return {"jsonrpc": "2.0", "id": req_id, "result": res}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def create_mcp_http_app(gateway: SkillWeaverMCPGateway) -> FastAPI:
    """创建 MCP Streamable HTTP JSON-RPC 服务（同时提供只读健康检查与工具清单端点）。"""
    app = FastAPI(title="SkillWeaver Legacy-Web-to-MCP Self-Healing Gateway")

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "verified_tools": len(gateway.list_tools()),
            "safety_policy": gateway.safety_policy,
            "enable_self_heal": gateway.enable_self_heal,
        }

    @app.get("/tools")
    def get_tools():
        return {"tools": gateway.list_tools()}

    @app.post("/mcp")
    async def mcp_rpc(request: Request):
        body = await request.json()
        resp = await gateway.handle_jsonrpc(body)
        if resp is None:
            return JSONResponse({"ok": True}, status_code=202)
        return JSONResponse(resp)

    return app


async def serve_stdio(gateway: SkillWeaverMCPGateway) -> None:
    """按 MCP 标准 stdio 逐行 JSON-RPC 2.0 协议提供服务。"""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        line = await reader.readline()
        if not line:
            break
        raw = line.decode("utf-8").strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
            resp = await gateway.handle_jsonrpc(msg)
        except Exception as e:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse/execution error: {e}"},
            }
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main() -> None:
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="SkillWeaver Legacy-Web-to-MCP Self-Healing Server")
    parser.add_argument("--store-dir", type=str, default=None, help="Path to skill_store/ directory")
    parser.add_argument("--kb-prefix", type=str, default=None, help="Current-format kb_post prefix")
    parser.add_argument("--base-url", type=str, default="http://127.0.0.1:8000", help="Target internal Web URL")
    parser.add_argument("--safety-policy", choices=["audit", "dry_run", "strict"], default="strict")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    args = parser.parse_args()

    gw = SkillWeaverMCPGateway.from_paths(
        store_dir=args.store_dir,
        kb_prefix=args.kb_prefix,
        base_url=args.base_url,
        safety_policy=args.safety_policy,
    )
    if args.transport == "stdio":
        asyncio.run(serve_stdio(gw))
    else:
        app = create_mcp_http_app(gw)
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
