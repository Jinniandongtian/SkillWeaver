import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from dashboard.app import app


class DeleteEvalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.client = TestClient(app)
        self.patch_root = patch('dashboard.app.LOGS_DIR', self.root)
        self.patch_root.start(); self.addCleanup(self.patch_root.stop)
        self.running = patch('dashboard.app.job_manager.is_running', return_value=False)
        self.mock_running = self.running.start(); self.addCleanup(self.running.stop)

    def make_run(self):
        d = self.root / 'eval_example'; d.mkdir()
        (d/'summary.json').write_text(json.dumps({'details': []}))
        (d/'trace.txt').write_text('audit')
        return d

    def test_delete_moves_all_files_and_does_not_delete_shared_library(self):
        source = self.make_run()
        library = self.root/'explore_library'; library.mkdir()
        r = self.client.delete('/api/eval-runs/eval_example')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(source.exists())
        self.assertEqual((self.root/r.json()['archived_to']/'trace.txt').read_text(), 'audit')
        self.assertTrue(library.exists())
        self.assertEqual(self.client.delete('/api/eval-runs/eval_example').status_code, 404)

    def test_running_job_blocks_delete(self):
        source = self.make_run(); self.mock_running.return_value = True
        self.assertEqual(self.client.delete('/api/eval-runs/eval_example').status_code, 409)
        self.assertTrue(source.exists())

    def test_non_evaluation_and_symlink_are_rejected(self):
        d = self.root/'explore_library'; d.mkdir()
        self.assertEqual(self.client.delete('/api/eval-runs/explore_library').status_code, 400)
        source = self.make_run()
        (self.root/'eval_link').symlink_to(source, target_is_directory=True)
        self.assertEqual(self.client.delete('/api/eval-runs/eval_link').status_code, 400)
        self.assertTrue(source.exists())

    def test_symlink_trash_cannot_redirect_archives(self):
        source = self.make_run()
        with tempfile.TemporaryDirectory() as outside:
            (self.root/'.deleted_evals').symlink_to(outside, target_is_directory=True)
            self.assertEqual(self.client.delete('/api/eval-runs/eval_example').status_code, 400)
            self.assertTrue(source.exists())

    def test_invalid_name_cannot_escape_logs(self):
        self.assertEqual(self.client.delete('/api/eval-runs/..').status_code, 404)
        self.assertEqual(self.client.delete('/api/eval-runs/invalid.name').status_code, 400)
