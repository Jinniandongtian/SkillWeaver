"""Unit & integration tests for SkillWeaver Observability & Control Dashboard v1."""

from fastapi.testclient import TestClient

from dashboard.app import app as dashboard_app
from mock_ops_admin.app import app as ops_app


def test_ops_admin_runtime_ui_version_toggle():
    client = TestClient(ops_app)

    r_v1 = client.post("/__admin/ui_version", params={"version": "v1"})
    assert r_v1.status_code == 200 and r_v1.json()["ui_version"] == "v1"
    page_v1 = client.get("/orders/ORD-2026-001").text
    assert "Update Order" in page_v1
    assert 'aria-label="Global Search"' not in page_v1

    r_v2 = client.post("/__admin/ui_version", params={"version": "v2"})
    assert r_v2.status_code == 200 and r_v2.json()["ui_version"] == "v2"
    page_v2 = client.get("/orders/ORD-2026-001").text
    assert "Save Order Changes" in page_v2
    assert 'aria-label="Global Search"' in page_v2

    state = client.get("/__admin/state").json()
    assert state["ui_version"] == "v2"

    # Restore v1 cleanly
    assert client.post("/__admin/ui_version", params={"version": "v1"}).status_code == 200


def test_dashboard_observability_and_security():
    client = TestClient(dashboard_app)

    # 1. Index HTML loads cleanly
    r_idx = client.get("/")
    assert r_idx.status_code == 200
    assert "SkillWeaver Control Center" in r_idx.text

    # 2. Explore runs list & v2 detail
    runs = client.get("/api/explore-runs").json()["runs"]
    run_names = {r["name"] for r in runs}
    assert "explore_mock_ops" in run_names
    assert "explore_mock_ops_v2" in run_names

    v2 = client.get("/api/explore-runs/explore_mock_ops_v2").json()
    assert v2["summary"]["total_skills"] == 3
    assert v2["summary"]["verified_skills"] == 3
    assert v2["summary"]["loop_guard_warn"] == 2
    assert v2["summary"]["loop_guard_abort"] == 1
    assert len(v2["feature_diff"]) >= 4
    fmap = {f["badge"]: f for f in v2["feature_diff"]}
    assert fmap["SiteProbe"]["enabled"] is True and "7" in fmap["SiteProbe"]["evidence"]
    assert fmap["LoopGuard"]["enabled"] is True and "软警告 2 次" in fmap["LoopGuard"]["evidence"]
    v1 = client.get("/api/explore-runs/explore_mock_ops").json()
    assert all(not f["enabled"] for f in v1["feature_diff"])
    assert len(v2["iterations"]) == 8
    assert v2["site_map"] is not None and len(v2["site_map"]["pages"]) == 7
    assert len(v2["negative_ledger"]) == 2
    added_union = [n for it in v2["iterations"] for n in it["added_skills"]]
    assert set(added_union) == {"create_product", "update_order_status", "filter_orders"}

    # 3. Tasks & Eval comparison
    tasks = client.get("/api/tasks").json()["tasks"]
    assert len(tasks) == 8
    evals = client.get("/api/eval-runs").json()["evals"]
    eval_names = {e["name"] for e in evals}
    assert "eval_exp0" in eval_names and "eval_exp1" in eval_names

    # 4. Trajectory replay & image endpoint
    tr = client.get("/api/trajectory", params={"rel_dir": "explore_mock_ops_v2/iter_4"}).json()
    assert len(tr["steps"]) == 5
    first_img = tr["steps"][0]["screenshot_after"]
    assert first_img is not None
    r_img = client.get("/api/image", params={"path": first_img})
    assert r_img.status_code == 200 and r_img.headers["content-type"].startswith("image/")

    # 5. Path traversal protection & input validation
    assert client.get("/api/image", params={"path": "../../.env"}).status_code == 404
    assert client.get("/api/trajectory", params={"rel_dir": "../mock_ops_admin"}).status_code == 404
    assert client.get("/api/explore-runs/..").status_code == 404
    r_bad_job = client.post(
        "/api/jobs/start",
        json={"job_type": "explore", "out_name": "../evil", "iterations": 1},
    )
    assert r_bad_job.status_code == 400

    # 6. WebShop Train Curriculum toggle in UI & API command wiring
    assert "chkWebshopCurriculum" in r_idx.text
    assert "expCurriculumSeed" in r_idx.text

    r_bad_curr = client.post(
        "/api/jobs/start",
        json={
            "job_type": "explore",
            "target_url": "http://127.0.0.1:8000",
            "out_name": "explore_ops_should_reject_curriculum_test",
            "iterations": 2,
            "webshop_train_curriculum": True,
        },
    )
    assert r_bad_curr.status_code == 400

    from unittest.mock import patch

    captured = {}

    def _fake_start(job_type, cmd):
        captured["job_type"] = job_type
        captured["cmd"] = cmd
        return {"running": True, "job_type": job_type, "command": " ".join(cmd)}

    with patch("dashboard.app._ensure_webshop_server_running"), patch(
        "dashboard.app.job_manager.start", side_effect=_fake_start
    ):
        r_ws_curr = client.post(
            "/api/jobs/start",
            json={
                "job_type": "explore",
                "target_url": "http://127.0.0.1:8003",
                "out_name": "explore_ws_curriculum_unit_test_tmp",
                "iterations": 10,
                "webshop_train_curriculum": True,
                "curriculum_seed": 77,
            },
        )
        assert r_ws_curr.status_code == 200
        assert "--webshop-train-curriculum" in captured["cmd"]
        idx_seed = captured["cmd"].index("--curriculum-seed")
        assert captured["cmd"][idx_seed + 1] == "77"

        # 7. WebShop execution_mode toggle in UI & API command wiring
        assert "evalExecutionMode" in r_idx.text
        r_ws_fc = client.post(
            "/api/jobs/start",
            json={
                "job_type": "eval_webshop",
                "out_name": "eval_ws_fc_unit_test_tmp",
                "num_tasks": 10,
                "execution_mode": "function_calling",
            },
        )
        assert r_ws_fc.status_code == 200
        assert "--execution-mode" in captured["cmd"]
        idx_em = captured["cmd"].index("--execution-mode")
        assert captured["cmd"][idx_em + 1] == "function_calling"


if __name__ == "__main__":
    test_ops_admin_runtime_ui_version_toggle()
    test_dashboard_observability_and_security()
    print("ALL DASHBOARD TESTS PASSED!")
