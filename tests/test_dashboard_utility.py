import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import dashboard.app as dashboard
import dashboard.data_loader as loader
from skillweaver.evolution.utility import SkillUtility, SkillTrace
from skillweaver.evolution.versioned_store import VersionedSkillStore
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase, load_knowledge_base


class DashboardUtilityTests(unittest.TestCase):
    def test_options_are_validated_and_forwarded_to_real_config(self):
        client = TestClient(dashboard.app)
        payload = {
            "job_type": "explore", "out_name": "explore_utility_test_tmp",
            "target_url": "http://127.0.0.1:8003", "webshop_train_curriculum": True,
            "enable_utility": True, "utility_check_every": 3, "utility_validation_size": 12,
            "utility_config": {"reward_weight": 2, "enable_toxic": False, "enable_zombie": True,
                               "enable_dominance": False, "dominance_similarity": 0.9},
        }
        captured = {}
        def start(kind, command):
            captured["cmd"] = command
            return {"running": True}
        with patch.object(dashboard, "_ensure_webshop_server_running"),              patch.object(dashboard.job_manager, "start", side_effect=start),              patch.object(dashboard.job_manager, "is_running", return_value=False):
            response = client.post("/api/jobs/start", json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            command = captured["cmd"]
            self.assertEqual(command[command.index("--utility-check-every") + 1], "3")
            config_path = Path(command[command.index("--utility-config-path") + 1])
            try:
                config = json.loads(config_path.read_text())
                self.assertEqual(config["reward_weight"], 2)
                self.assertFalse(config["enable_toxic"])
                self.assertFalse(config["enable_dominance"])
            finally:
                config_path.unlink()
            response = client.post("/api/jobs/start", json={**payload, "enable_utility": False})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(captured["cmd"][captured["cmd"].index("--utility-check-every") + 1], "0")
            self.assertNotIn("--utility-config-path", captured["cmd"])
        self.assertEqual(client.post("/api/jobs/start", json={**payload, "webshop_train_curriculum": False}).status_code, 400)
        self.assertEqual(client.post("/api/jobs/start", json={**payload, "utility_config": {"step_scale": 0}}).status_code, 422)

    def test_rule_toggles_change_pruning_behavior(self):
        from skillweaver.evolution.utility import UtilityConfig
        with tempfile.TemporaryDirectory() as directory:
            kb = KnowledgeBase()
            kb._apply('async def prim_read(page):\n    """Read."""\n    return 1', "initial")
            kb.mark_all_as_tested()
            store = VersionedSkillStore()
            store.import_knowledge_base(kb.code, kb.metadata)
            utility = SkillUtility(Path(directory) / "utility.json", {"train"},
                                   UtilityConfig(enable_toxic=False, enable_zombie=False, enable_dominance=False))
            for index in range(3):
                utility.record(str(index), "train", "train_explore",
                               SkillTrace({"prim_read": 1}, {"prim_read": 1},
                                          [{"name": "prim_read", "exception": True, "empty": False}]),
                               None, 1, 10)
            self.assertEqual(utility.prune(store, kb), [])
            self.assertIsNotNone(store.get_active_verified("prim_read"))

    def test_out_badge_data_and_batch_restore_update_frozen_and_latest_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            logs = Path(directory)
            run = logs / "explore_utility"
            (run / "iter_0").mkdir(parents=True)
            kb = KnowledgeBase()
            kb._apply('async def prim_read(page):\n    """Read."""\n    return 1\n\n'
                      'async def workflow(page):\n    """Read."""\n    return await prim_read(page)', "initial")
            kb.mark_all_as_tested()
            store = VersionedSkillStore()
            store.import_knowledge_base(kb.code, kb.metadata)
            utility = SkillUtility(run / "utility_telemetry.json", {"train"})
            for i in range(3):
                trace = SkillTrace({"prim_read": 1}, {"prim_read": 12},
                                   [{"name": "prim_read", "exception": True, "empty": False}])
                utility.record(str(i), "train", "train_explore", trace, None, 1, 12)
            utility.prune(store, kb, periodic=False)
            store.save(run / "skill_store")
            kb.save(str(run / "iter_0/kb_post"))
            kb.save(str(run / "kb_frozen"))
            with patch.object(dashboard, "LOGS_DIR", logs), patch.object(loader, "LOGS_DIR", logs),                  patch.object(dashboard.job_manager, "is_running", return_value=False):
                client = TestClient(dashboard.app)
                detail = client.get("/api/explore-runs/explore_utility").json()
                self.assertEqual(detail["summary"]["out_skills"], 2)
                retired = {skill["name"]: skill for skill in detail["skills"]}
                self.assertTrue(retired["prim_read"]["can_restore"])
                self.assertEqual(retired["prim_read"]["restore_count"], 2)
                self.assertEqual(retired["prim_read"]["utility"]["calls"], 3)
                response = client.post("/api/explore-runs/explore_utility/restore",
                                       json={"skill_name": "prim_read"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(set(response.json()["restored_skills"]), {"prim_read", "workflow"})
                updated = client.get("/api/explore-runs/explore_utility").json()
                self.assertEqual(updated["summary"]["out_skills"], 0)
                self.assertEqual(updated["summary"]["verified_skills"], 2)
                self.assertIn("prim_read", load_knowledge_base(str(run / "kb_frozen")).code)
                self.assertIn("workflow", load_knowledge_base(str(run / "iter_0/kb_post")).code)
                self.assertEqual(client.post("/api/explore-runs/explore_utility/restore",
                                            json={"skill_name": "prim_read"}).status_code, 200)
                self.assertEqual(client.post("/api/explore-runs/explore_utility/restore",
                                            json={"skill_name": "missing"}).status_code, 400)
                with patch.object(dashboard.job_manager, "is_running", return_value=True):
                    self.assertEqual(client.post("/api/explore-runs/explore_utility/restore",
                                                json={"skill_name": "prim_read"}).status_code, 409)
                self.assertEqual(client.post("/api/explore-runs/%2E%2E/restore",
                                            json={"skill_name": "prim_read"}).status_code, 404)
