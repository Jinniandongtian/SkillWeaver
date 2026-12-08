import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from benchmarks.webshop_server import app, engine
from eval_baseline import verify_task
from skillweaver.agent import _restricted_skill_action
from skillweaver.knowledge_base.knowledge_base import load_knowledge_base
from skillweaver.util.perfmon import monitor


class ReviewRegressionTests(unittest.TestCase):
    def test_two_shoppers_keep_their_assigned_task(self):
        a, b = TestClient(app), TestClient(app)
        first, second = engine.get_tasks("test")[:2]
        for client, task in ((a, first), (b, second)):
            client.post("/__webshop/session/reset", params={"task_id": task["task_id"]}).raise_for_status()
        for client, task in ((a, first), (b, second)):
            self.assertEqual(client.get("/__webshop/session/state").json()["task_id"], task["task_id"])

    def test_count_and_linked_order_are_verified(self):
        tasks = json.loads((Path(__file__).parents[1] / "mock_ops_admin/tasks.json").read_text())
        orders = [{"status": "paid"} for _ in range(3)]
        order = {"order_id": "ORD-2026-008", "status": "completed"}
        ticket = {"ticket_id": "TKT-501", **tasks[4]["verify"]["expect"]}
        response = Mock()
        response.json.return_value = {"orders": orders + [order], "tickets": [ticket]}
        with patch("eval_baseline.requests.get", return_value=response):
            for count in (3, 13):
                self.assertEqual(verify_task("", tasks[-1], [{"terminate_with_result": f"{count} paid orders"}]), count == 3)
            self.assertFalse(verify_task("", tasks[4], []))
            order["status"] = "refunded"
            self.assertTrue(verify_task("", tasks[4], []))

    def test_legacy_skill_and_restricted_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = str(Path(directory) / "legacy")
            Path(prefix + "_code.py").write_text("async def lookup(page, name: str):\n    return name\n")
            with self.assertRaisesRegex(ValueError, "metadata is required"):
                load_knowledge_base(prefix)

    def test_parallel_iterations_have_separate_token_counts(self):
        async def worker(tokens):
            monitor.start_iteration()
            monitor.log_token_usage("test", "offline", tokens, 0)
            await asyncio.sleep(0)
            return [v["input_tokens"] for v in monitor.token_usages]

        async def run():
            return await asyncio.gather(worker(3), worker(7))

        self.assertEqual(asyncio.run(run()), [[3], [7]])
