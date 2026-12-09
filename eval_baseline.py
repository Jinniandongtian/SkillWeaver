"""轻量级自动评测脚本：支持 Exp 0/1/2 以及 UI v2 改版对照实验（Exp 3A / 3B / 3C）。

典型命令（在 SkillWeaver 目录下）：
  # Exp 3A: UI v2 改版 + 无自愈（原版生产模式）
  .venv/bin/python eval_baseline.py --kb-prefix logs/explore_mock_ops_v3/iter_7/kb_post --out-dir logs/eval_exp3a_uiv2_no_heal --ui-version v2 --retrieval-mode hybrid_rerank --enable-loop-guard --no-allow-recovery --no-enable-self-heal

  # Exp 3B: UI v2 改版 + 仅运行期单步救场（不热修技能库）
  .venv/bin/python eval_baseline.py --kb-prefix logs/explore_mock_ops_v3/iter_7/kb_post --out-dir logs/eval_exp3b_uiv2_recovery_only --ui-version v2 --retrieval-mode hybrid_rerank --enable-loop-guard --allow-recovery --no-enable-self-heal

  # Exp 3C: UI v2 改版 + Stagehand 单步自愈 + AST 定点热修 + 三态版本库晋升
  .venv/bin/python eval_baseline.py --kb-prefix logs/explore_mock_ops_v3/iter_7/kb_post --out-dir logs/eval_exp3c_uiv2_self_heal --ui-version v2 --retrieval-mode hybrid_rerank --enable-loop-guard --allow-recovery --enable-self-heal
"""

from skillweaver.util.job_progress import JobProgress
import asyncio
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

import dotenv
import requests
import typer
from playwright.async_api import async_playwright

from skillweaver.attempt_task import attempt_task
from skillweaver.environment import make_browser
from skillweaver.environment.patches import apply_patches
from skillweaver.evolution.self_healer import ProductionSelfHealer
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase, load_knowledge_base
from skillweaver.lm import LM, resolve_lm_temperature
from skillweaver.util.perfmon import monitor

dotenv.load_dotenv(override=True)


def verify_task(base_url: str, task_item: dict, actions: list[dict]) -> bool:
    """Hard Verifier：通过隐藏接口查 SQLite 终态（只读查询题则检查最终回答）。"""
    spec = task_item.get("verify")
    response = requests.get(f"{base_url}/__admin/state", timeout=5)
    response.raise_for_status()
    state = response.json()
    if spec is None:
        answer = str(actions[-1].get("terminate_with_result", "")) if actions else ""
        count = sum(row["status"] == "paid" for row in state["orders"])
        numbers = re.findall(r"(?<![\w.-])\d+(?![\w.]|\.\d)", answer.rstrip(". "))
        return numbers == [str(count)]
    for check in [spec, *spec.get("additional", [])]:
        rows = state[check["table"]]
        row = next((r for r in rows if r.get(check["key"]) == check["value"]), None)
        if row is None or any(row.get(k) != v for k, v in check["expect"].items()):
            return False
    return True


def _init_versioned_store_for_kb(kb_prefix: Optional[str], kb: KnowledgeBase) -> VersionedSkillStore:
    """优先复用同批次的 skill_store/registry.json，否则导入已验证格式的技能库。"""
    if kb_prefix:
        p = Path(kb_prefix).resolve()
        # 形如 logs/explore_mock_ops_v4/iter_7/kb_post -> 向上找 logs/explore_mock_ops_v4/skill_store
        candidate_store = p.parent.parent / "skill_store"
        if (candidate_store / "registry.json").exists():
            return VersionedSkillStore.load(candidate_store)
    store = VersionedSkillStore()
    if kb.code.strip():
        store.import_knowledge_base(kb.code, kb.metadata)
    return store


async def run_eval(
    base_url: str,
    kb_prefix: Optional[str],
    lm_name: str,
    out_dir: str,
    max_steps: int,
    enable_loop_guard: bool = False,
    retrieval_mode: str = "llm",
    ui_version: Optional[str] = None,
    allow_recovery: bool = False,
    enable_self_heal: bool = False,
    enable_fast_path: bool = False,
    fast_path_min_prob: float = 0.70,
    safety_policy: str = "audit",
    enable_kv_cache_context: bool = True,
    temperature: Optional[float] = None,
):
    if enable_self_heal:
        raise ValueError("Formal evaluation is read-only. Run skill healing and pruning in exploration.")
    temperature = resolve_lm_temperature(temperature)
    kb = load_knowledge_base(kb_prefix) if kb_prefix else KnowledgeBase()
    os.makedirs(out_dir, exist_ok=True)
    apply_patches()

    # 若显式指定 UI 版本（v1 / v2），评测前自动切换靶场前端版本；否则读取当前版本落盘记录
    if ui_version is not None:
        r_ui = requests.post(
            f"{base_url}/__admin/ui_version",
            params={"version": ui_version.lower()},
            timeout=5,
        )
        r_ui.raise_for_status()
        active_ui_version = r_ui.json().get("ui_version", ui_version.lower())
    else:
        try:
            active_ui_version = requests.get(f"{base_url}/__admin/state", timeout=5).json().get("ui_version", "v1")
        except Exception:
            active_ui_version = "v1"

    effective_allow_recovery = bool(allow_recovery or enable_self_heal)

    tasks = json.load(open("mock_ops_admin/tasks.json"))
    lm = LM(lm_name, default_kwargs={"temperature": temperature} if temperature is not None else {})
    if kb_prefix:
        kb.hide_unverified = True

    self_healer: ProductionSelfHealer | None = None
    if enable_self_heal and kb_prefix:
        vstore = _init_versioned_store_for_kb(kb_prefix, kb)
        self_healer = ProductionSelfHealer(
            knowledge_base=kb,
            versioned_store=vstore,
            store_dir=os.path.join(out_dir, "healed_skill_store"),
            enforce_quality_gates=True,
        )

    results = []
    progress = JobProgress(len(tasks), "题")
    async with async_playwright() as p:
        for item in tasks:
            progress.begin(item["task_id"] if "task_id" in item else item["id"])
            requests.post(f"{base_url}/__admin/reset", timeout=5)
            monitor.reset()
            t0 = time.time()
            task_store_dir = os.path.join(out_dir, item["id"])
            # 复用同名 out_dir 重跑时先清理旧轨迹目录，防止残留旧步数文件污染 Dashboard 回放
            if os.path.exists(task_store_dir):
                shutil.rmtree(task_store_dir, ignore_errors=True)
            browser = await make_browser(p, base_url, headless=True)
            try:
                _, actions = await attempt_task(
                    browser,
                    lm,
                    {"type": "prod", "task": item["task"]},
                    max_steps=max_steps,
                    knowledge_base=kb,
                    store_dir=task_store_dir,
                    allow_recovery=effective_allow_recovery,
                    enable_loop_guard=enable_loop_guard,
                    retrieval_mode=retrieval_mode,
                    self_healer=self_healer,
                    task_id=item["id"],
                    enable_fast_path=enable_fast_path,
                    fast_path_min_prob=fast_path_min_prob,
                    safety_policy=safety_policy,
                    enable_kv_cache_context=enable_kv_cache_context,
                )
            finally:
                await browser.close()

            elapsed = round(time.time() - t0, 2)
            ok = verify_task(base_url, item, actions)
            usages = monitor.as_dict().get("token_usages", [])
            input_tokens = sum(u.get("input_tokens", 0) for u in usages)
            cached_tokens = sum(u.get("cached_tokens", 0) for u in usages)
            tokens = sum(u.get("input_tokens", 0) + u.get("output_tokens", 0) for u in usages)
            recov_cnt = sum(
                len((a.get("result") or {}).get("recovery_results") or [])
                for a in actions
            )
            hotfix_cnt = sum(
                sum(1 for h in (a.get("hotfix_events") or []) if h.get("applied"))
                for a in actions
            )
            fp_path = os.path.join(task_store_dir, "fast_path.json")
            fp_data = json.load(open(fp_path, encoding="utf-8")) if os.path.exists(fp_path) else {}
            fp_hit = bool(fp_data.get("succeeded", False))
            safety_blocked = bool(fp_data.get("blocked_by_safety", False))
            rec = {
                "id": item["id"],
                "success": ok,
                "steps": len(actions),
                "time_s": elapsed,
                "tokens": tokens,
                "input_tokens": input_tokens,
                "cached_tokens": cached_tokens,
                "recovery_count": recov_cnt,
                "hotfix_count": hotfix_cnt,
                "fast_path_hit": fp_hit,
                "safety_blocked": safety_blocked,
            }
            results.append(rec)
            progress.finish(item["task_id"] if "task_id" in item else item["id"])
            print(
                f"{item['id']} | ui={active_ui_version} | ok={ok} | steps={len(actions)} "
                f"| time={elapsed}s | tokens={tokens} (cache={cached_tokens}) | fast={fp_hit} | recov={recov_cnt} | hotfix={hotfix_cnt}"
            )

    if self_healer is not None:
        kb.save(os.path.join(out_dir, "healed_kb"))
        with open(os.path.join(out_dir, "hotfix_events.json"), "w", encoding="utf-8") as f:
            json.dump([e.to_dict() for e in self_healer.events], f, indent=2, ensure_ascii=False)

    n = len(results)
    applied_events = [e for e in (self_healer.events if self_healer else []) if e.applied]
    total_input_tok = sum(r["input_tokens"] for r in results)
    total_cached_tok = sum(r["cached_tokens"] for r in results)
    summary = {
        "kb_prefix": kb_prefix,
        "lm_name": lm_name,
        "temperature": temperature,
        "ui_version": active_ui_version,
        "retrieval_mode": retrieval_mode,
        "enable_loop_guard": enable_loop_guard,
        "allow_recovery": effective_allow_recovery,
        "enable_self_heal": enable_self_heal,
        "enable_fast_path": enable_fast_path,
        "safety_policy": safety_policy,
        "enable_kv_cache_context": enable_kv_cache_context,
        "success_rate": round(sum(r["success"] for r in results) / n, 4),
        "avg_steps": round(sum(r["steps"] for r in results) / n, 2),
        "avg_time_s": round(sum(r["time_s"] for r in results) / n, 2),
        "avg_tokens": round(sum(r["tokens"] for r in results) / n, 1),
        "fast_path_hit_rate": round(sum(1 for r in results if r["fast_path_hit"]) / n, 4),
        "safety_blocked_count": sum(1 for r in results if r["safety_blocked"]),
        "total_cached_tokens": total_cached_tok,
        "cache_hit_rate": round(total_cached_tok / total_input_tok, 4) if total_input_tok > 0 else 0.0,
        "total_recoveries": sum(r["recovery_count"] for r in results),
        "total_hotfixes": len(applied_events),
        "healed_skills": sorted({e.skill_name for e in applied_events}),
        "details": results,
    }
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    print("\n=== SUMMARY ===")
    print(json.dumps({k: v for k, v in summary.items() if k != "details"}, indent=2, ensure_ascii=False))
    try:
        await lm.client.close()
    except Exception:
        pass


def cli(
    base_url: str = "http://127.0.0.1:8000",
    kb_prefix: Optional[str] = None,
    lm_name: str = os.getenv("DEFAULT_LM_NAME", "deepseek-flash"),
    out_dir: str = "logs/eval_exp0",
    max_steps: int = 10,
    enable_loop_guard: bool = False,
    retrieval_mode: str = "llm",
    ui_version: Optional[str] = None,
    allow_recovery: bool = False,
    enable_self_heal: bool = False,
    enable_fast_path: bool = False,
    fast_path_min_prob: float = 0.70,
    safety_policy: str = "audit",
    enable_kv_cache_context: bool = True,
    temperature: Optional[float] = None,
):
    exit_code = 0
    try:
        asyncio.run(
            run_eval(
                base_url=base_url,
                kb_prefix=kb_prefix,
                lm_name=lm_name,
                temperature=temperature,
                out_dir=out_dir,
                max_steps=max_steps,
                enable_loop_guard=enable_loop_guard,
                retrieval_mode=retrieval_mode,
                ui_version=ui_version,
                allow_recovery=allow_recovery,
                enable_self_heal=enable_self_heal,
                enable_fast_path=enable_fast_path,
                fast_path_min_prob=fast_path_min_prob,
                safety_policy=safety_policy,
                enable_kv_cache_context=enable_kv_cache_context,
            )
        )
    except Exception:
        exit_code = 1
        import traceback
        traceback.print_exc()
    finally:
        # 刷新输出并强制退出，避免 Playwright / ONNX / httpx 残留后台线程导致进程挂起
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exit_code)


if __name__ == "__main__":
    typer.run(cli)
