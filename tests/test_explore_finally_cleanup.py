"""Regression test: verify _run_explore_iteration finally-cleanup on runtime exception."""

import asyncio
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skillweaver import explore as explore_mod
from skillweaver.exploration.negative_ledger import NegativeLedger
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase
from skillweaver.util.perfmon import monitor


async def _run_test():
    with tempfile.TemporaryDirectory() as tmp:
        kb = KnowledgeBase()
        ledger = NegativeLedger(cooldown_iters=2, runtime_cooldown_iters=1, max_retries=2)

        fake_state = SimpleNamespace(
            screenshot=None,
            get_axtree_string=lambda: "document {}",
        )
        fake_tracing = SimpleNamespace(
            start=AsyncMock(),
            stop=AsyncMock(),
        )
        fake_page = SimpleNamespace(
            url="http://127.0.0.1:8000/",
            goto=AsyncMock(),
        )
        fake_browser = SimpleNamespace(
            observe=AsyncMock(return_value=fake_state),
            context=SimpleNamespace(tracing=fake_tracing),
            active_page=fake_page,
        )

        async def fake_choose_explore(*args, **kwargs):
            monitor.log_token_usage("choose", "openai:test", 123, 45)
            return ({"task": {"type": "explore", "task": "Resolve ticket TKT-501"}}, {"type": "explore", "task": "Resolve ticket TKT-501"})

        async def crashing_attempt_task(*args, **kwargs):
            monitor.log_token_usage("agent", "openai:test", 500, 100)
            raise RuntimeError("simulated mid-iteration crash")

        monitor.reset()
        with patch.object(explore_mod, "_choose_explore_task", side_effect=fake_choose_explore), patch.object(
            explore_mod, "attempt_task", side_effect=crashing_attempt_task
        ):
            await explore_mod._run_explore_iteration(
                store_dir=tmp,
                iteration=0,
                browser=fake_browser,
                agent_lm=None,  # type: ignore[arg-type]
                success_check_lm=None,  # type: ignore[arg-type]
                api_synthesis_lm=None,  # type: ignore[arg-type]
                knowledge_base=kb,
                explore_schedule="test_probability:0.0",
                is_live_website=False,
                allow_recovery=False,
                allow_retrieval_module=False,
                return_home_every_n_iterations=1,
                base_url="http://127.0.0.1:8000",
                negative_ledger=ledger,
            )

        iter0 = os.path.join(tmp, "iter_0")
        # 1. error.txt written
        assert os.path.exists(os.path.join(iter0, "error.txt"))
        # 2. kb_post snapshot saved in finally (no gap!)
        assert os.path.exists(os.path.join(iter0, "kb_post_code.py"))
        assert os.path.exists(os.path.join(iter0, "kb_post_metadata.json"))
        # 3. perfmon.json flushed AND global monitor reset (zero token bleed!)
        perf = json.load(open(os.path.join(iter0, "perfmon.json")))
        tot_tok = sum(u["input_tokens"] + u["output_tokens"] for u in perf["token_usages"])
        assert tot_tok == 123 + 45 + 500 + 100, tot_tok
        assert monitor.token_usages == [], f"monitor leaked tokens: {monitor.token_usages}"
        # 4. NegativeLedger recorded runtime_error with cooldown (NOT permanent ban!)
        saved_ledger = json.load(open(os.path.join(tmp, "negative_ledger.json")))
        assert len(saved_ledger) == 1
        assert saved_ledger[0]["category"] == "runtime_error"
        assert saved_ledger[0]["status"] == "cooldown"
        assert saved_ledger[0]["cooldown_until"] == 1
        assert "RuntimeError: simulated mid-iteration crash" in saved_ledger[0]["reason"]
        # 5. Tracing stopped cleanly
        fake_tracing.stop.assert_awaited_once()


if __name__ == "__main__":
    asyncio.run(_run_test())
    print("EXPLORE FINALLY CLEANUP TEST PASSED!")
