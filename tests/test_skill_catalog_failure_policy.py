"""Cross-site failure policy: availability, semantic intent, page evidence and cooldowns."""

import unittest
from pathlib import Path

from skillweaver.execution.failure_attribution import classify_failure
from skillweaver.execution.skill_catalog import SkillCatalog, SkillProfile
from skillweaver.execution.working_memory import TaskWorkingMemory
from skillweaver.exploration.loop_guard import LoopGuard
from skillweaver.knowledge_base.knowledge_base import KnowledgeBase


def catalog():
    return SkillCatalog(
        [
            SkillProfile("search_records", "atomic", "search"),
            SkillProfile(
                "read_details", "atomic", "read", page_patterns=("/records/<id>",)
            ),
            SkillProfile(
                "choose_fields", "atomic", "stage", page_patterns=("/records/<id>",)
            ),
            SkillProfile(
                "commit_record", "atomic", "commit", page_patterns=("/records/<id>",)
            ),
            SkillProfile(
                "sub_workflow",
                "composite",
                "search",
                ("search_records", "read_details"),
            ),
            SkillProfile("main_workflow", "composite", "read", ("sub_workflow",)),
            SkillProfile(
                "other_workflow", "composite", "read", page_patterns=("/records/<id>",)
            ),
            SkillProfile("draft_reader", "atomic", "read", verified=False),
            SkillProfile("hidden_reader", "atomic", "read"),
        ]
    )


def memory(**kwargs):
    index = catalog()
    return TaskWorkingMemory(
        skill_catalog=index,
        visible_skill_names=set(index.profiles) - {"hidden_reader"},
        required_capability="commit",
        fallback_tool="execute_playwright_code",
        **kwargs
    )


def action(name, output=None, *, exception=None, validation_error=""):
    result = {"output": output, "exception": exception}
    return {
        "tool_calls": [{"name": name, "arguments": {"query": "records"}}],
        "tool_results": [
            {
                "name": name,
                "execution_result": result,
                "validation_error": validation_error,
            }
        ],
        "result": result,
    }


class CatalogTests(unittest.TestCase):
    def test_builder_keeps_full_metadata_index_even_when_drafts_are_hidden(self):
        code = '''async def scan(page):
    """Search records.
    Layer: atomic
    Capability: search
    """
    return None

async def load_record(page):
    """Read a record.
    Layer: atomic
    Capability: read
    Precondition: already on /records/<id>.
    """
    return None

async def workflow(page):
    """Inspect records.
    Layer: composite
    Capability: read
    """
    await scan(page)
    return await load_record(page)
'''
        kb = KnowledgeBase(code=code)
        for fn in kb.get_functions(force_return_all=True):
            kb.metadata["functions"][fn["name"]] = {
                "test_count": int(fn["name"] != "scan")
            }
        kb.hide_unverified = True
        index = SkillCatalog.from_knowledge_base(kb)
        self.assertEqual(set(index.profiles), {"scan", "load_record", "workflow"})
        self.assertFalse(index.profiles["scan"].verified)
        self.assertEqual(
            index.profiles["workflow"].dependencies, ("load_record", "scan")
        )
        self.assertEqual(index.profiles["load_record"].capability, "read")
        self.assertTrue(index.profiles["load_record"].allow_void_return)
        self.assertEqual(index.atomic_dependencies("workflow"), {"scan", "load_record"})
        self.assertEqual(
            index.profiles["load_record"].page_patterns, ("/records/<id>",)
        )

    def test_dependency_closure_is_cycle_safe(self):
        index = SkillCatalog(
            [
                SkillProfile("a", "composite", "read", ("b",)),
                SkillProfile("b", "composite", "read", ("a", "reader")),
                SkillProfile("reader", "atomic", "read"),
            ]
        )
        self.assertEqual(index.atomic_dependencies("a"), {"reader"})

    def test_visibility_verification_disable_cooldown_and_page_reasons_are_auditable(
        self,
    ):
        index = catalog()
        result = index.recommend(
            failed_skill="main_workflow",
            category="filter_miss",
            visible=set(index.profiles) - {"hidden_reader"},
            disabled={"search_records"},
            cooldown={"read_details"},
            url="/records/R1",
            required_capability="commit",
        )
        self.assertEqual(result.rejected["search_records"], "disabled")
        self.assertEqual(result.rejected["read_details"], "on_cooldown")
        self.assertEqual(result.rejected["draft_reader"], "not_verified")
        self.assertEqual(
            result.rejected["hidden_reader"], "not_visible_in_current_task"
        )
        result = index.recommend(
            failed_skill="main_workflow",
            category="needs_followup",
            visible=set(index.profiles),
            disabled=set(),
            cooldown=set(),
            url="/dashboard",
            required_capability="commit",
        )
        self.assertNotIn("commit_record", result.skills)
        self.assertEqual(result.rejected["commit_record"], "page_precondition_mismatch")

    def test_commit_is_not_recommended_for_a_read_only_goal(self):
        index = catalog()
        result = index.recommend(
            failed_skill="main_workflow",
            category="needs_followup",
            visible=set(index.profiles),
            disabled=set(),
            cooldown=set(),
            url="/records/R1",
            required_capability="read",
        )
        self.assertNotIn("commit_record", result.skills)
        self.assertEqual(
            result.rejected["commit_record"], "task_does_not_require_commit"
        )


class AttributionTests(unittest.TestCase):
    def test_categories_and_error_precedence(self):
        for expected, output, exception, error in [
            ("filter_miss", {"status": "no_match"}, None, ""),
            ("filter_miss", {"status": "keyword_mismatch"}, None, ""),
            ("needs_followup", {"status": "options_required"}, None, ""),
            ("needs_followup", {"outcome": "incomplete"}, None, ""),
            ("arg_error", None, {"type": "TypeError"}, ""),
            ("arg_error", {"status": "success"}, None, "Missing required field"),
            ("arg_error", {"status": "not_offered"}, None, ""),
            (
                "locator_or_env",
                None,
                {"type": "TimeoutError", "args": ["selector timeout"]},
                "",
            ),
            (
                "locator_or_env",
                None,
                {"type": "Error", "args": ["strict mode violation"]},
                "",
            ),
        ]:
            with self.subTest(expected=expected, output=output):
                wm = memory()
                update = wm.observe_action(
                    step=0,
                    action=action(
                        "main_workflow",
                        output,
                        exception=exception,
                        validation_error=error,
                    ),
                    relative_url="/records/R1",
                )
                self.assertEqual(update.failure_category, expected)
                self.assertTrue(update.is_semantic_failure)

    def test_missing_or_malformed_receipt_is_not_automatically_void_failure(self):
        self.assertIsNone(
            classify_failure(
                status_label="invalid", receipt_class="invalid", output=None
            )
        )
        self.assertEqual(
            classify_failure(
                status_label="invalid",
                receipt_class="invalid",
                output={"outcome": "nonsense"},
            ),
            "arg_error",
        )

    def test_void_requires_two_unchanged_observations(self):
        wm = memory()
        wm.set_initial_state("/records/R1", "Details")
        first = wm.observe_action(
            step=0,
            action=action("choose_fields"),
            relative_url="/records/R1",
            axtree_string="Details",
        )
        second = wm.observe_action(
            step=1,
            action=action("choose_fields"),
            relative_url="/records/R1",
            axtree_string="Details",
        )
        self.assertIsNone(first.failure_category)
        self.assertEqual(second.failure_category, "no_progress_void")
        self.assertFalse(wm.active_cooldown_skills())

    def test_url_or_a11y_progress_resets_void_and_semantic_streaks(self):
        for next_url, next_ax in [
            ("/records/R2", "Details"),
            ("/records/R1", "Details with selected field"),
        ]:
            with self.subTest(url=next_url, ax=next_ax):
                wm = memory()
                wm.set_initial_state("/records/R1", "Details")
                wm.observe_action(
                    step=0,
                    action=action("choose_fields", {"outcome": "failure"}),
                    relative_url="/records/R1",
                    axtree_string="Details",
                )
                update = wm.observe_action(
                    step=1,
                    action=action("choose_fields"),
                    relative_url=next_url,
                    axtree_string=next_ax,
                )
                self.assertTrue(update.page_changed)
                self.assertFalse(update.is_semantic_failure)
                self.assertEqual(wm.consecutive_semantic_failures, 0)

    def test_unknown_page_evidence_does_not_count_void_failures(self):
        wm = memory()
        for step in range(4):
            update = wm.observe_action(
                step=step, action=action("choose_fields"), relative_url="/records/R1"
            )
            self.assertFalse(update.is_semantic_failure)
            self.assertIsNone(update.page_changed)

    def test_void_read_and_declared_idempotent_action_do_not_trigger_no_progress_guard(
        self,
    ):
        for profile in [
            SkillProfile("read", "atomic", "read"),
            SkillProfile("idempotent", "atomic", "stage", allow_void_return=True),
        ]:
            with self.subTest(profile=profile.name):
                wm = TaskWorkingMemory(skill_catalog=SkillCatalog([profile]))
                guard = LoopGuard()
                guard.reset_initial_state("/records/R1", "Details")
                wm.set_initial_state("/records/R1", "Details")
                for step in range(4):
                    update = wm.observe_action(
                        step=step,
                        action=action(profile.name),
                        relative_url="/records/R1",
                        axtree_string="Details",
                    )
                    decision = guard.observe_step(
                        step,
                        "read()",
                        "/records/R1",
                        "Details",
                        semantic_failure_signature=update.semantic_failure_signature,
                        allow_unchanged_state=update.void_return_allowed,
                    )
                    self.assertFalse(update.is_semantic_failure)
                    self.assertEqual(decision.status, "ok")


class CooldownAndAlternativesTests(unittest.TestCase):
    def test_composite_filter_miss_prefers_own_transitive_atomic_dependencies(self):
        wm = memory()
        for step in range(3):
            update = wm.observe_action(
                step=step,
                action=action("main_workflow", {"status": "no_match"}),
                relative_url="/records/R1",
            )
        self.assertEqual(
            set(update.recommended_skills[:2]), {"search_records", "read_details"}
        )
        self.assertEqual(update.newly_cooled_down, ["main_workflow"])
        self.assertEqual(update.active_cooldowns, {"main_workflow": 2})
        self.assertIn("WorkingMemory Cooldown", update.escalation_warning)

    def test_followup_recommends_stage_and_commit_and_never_research(self):
        wm = memory()
        for step in range(3):
            update = wm.observe_action(
                step=step,
                action=action("main_workflow", {"status": "options_required"}),
                relative_url="/records/R1",
            )
        self.assertIn("choose_fields", update.recommended_skills)
        self.assertIn("commit_record", update.recommended_skills)
        self.assertNotIn("search_records", update.recommended_skills)
        self.assertIn("Do not restart search", update.escalation_warning)
        self.assertEqual(update.active_cooldowns, {"main_workflow": 2})

    def test_composite_argument_errors_never_cooldown_and_repair_schema(self):
        wm = memory()
        for step in range(6):
            update = wm.observe_action(
                step=step,
                action=action("main_workflow", validation_error="missing query"),
                relative_url="/records/R1",
            )
        self.assertFalse(update.active_cooldowns)
        self.assertEqual(update.recommended_skills, [])
        self.assertIn("schema", update.escalation_warning)

    def test_atomic_filter_misses_and_argument_errors_do_not_disable_substrate(self):
        for output, error in [({"status": "not_found"}, ""), (None, "wrong type")]:
            wm = memory()
            for step in range(6):
                update = wm.observe_action(
                    step=step,
                    action=action("search_records", output, validation_error=error),
                    relative_url="/records/R1",
                )
            self.assertFalse(update.active_cooldowns)
            self.assertIn("read_details", update.recommended_skills)
            self.assertEqual(len(wm.tried_queries), 6)

    def test_only_timed_out_atomic_gets_one_step_cooldown(self):
        wm = memory()
        for step in range(3):
            update = wm.observe_action(
                step=step,
                action=action("choose_fields", exception={"type": "TimeoutError"}),
                relative_url="/records/R1",
            )
        self.assertEqual(update.active_cooldowns, {"choose_fields": 1})
        self.assertIn("read_details", update.recommended_skills)
        self.assertIn("execute_playwright_code", update.escalation_warning)
        wm.observe_action(
            step=3,
            action=action("read_details", {"outcome": "success"}),
            relative_url="/records/R1",
        )
        self.assertFalse(wm.active_cooldown_skills())

    def test_parameter_error_breaks_atomic_locator_failure_streak(self):
        wm = memory()
        wm.observe_action(
            step=0,
            action=action("choose_fields", exception={"type": "TimeoutError"}),
            relative_url="/records/R1",
        )
        wm.observe_action(
            step=1,
            action=action("choose_fields", validation_error="bad option"),
            relative_url="/records/R1",
        )
        wm.observe_action(
            step=2,
            action=action("choose_fields", exception={"type": "TimeoutError"}),
            relative_url="/records/R1",
        )
        self.assertEqual(wm.skill_fail_streaks["choose_fields"], 1)
        self.assertFalse(wm.active_cooldown_skills())

    def test_raw_failure_routes_to_available_skills_for_current_page(self):
        for url, expected, forbidden in [
            ("/", {"search_records"}, {"choose_fields", "commit_record"}),
            (
                "/records/R1",
                {"read_details", "choose_fields", "commit_record"},
                {"search_records"},
            ),
        ]:
            wm = memory()
            update = wm.observe_action(
                step=0,
                action=action("execute_playwright_code", exception={"type": "Error"}),
                relative_url=url,
            )
            self.assertTrue(expected <= set(update.recommended_skills))
            self.assertFalse(forbidden & set(update.recommended_skills))
            self.assertFalse(wm.active_cooldown_skills())

    def test_disabling_candidate_refreshes_prompt_without_ever_exposing_hidden_names(
        self,
    ):
        wm = memory()
        wm.observe_action(
            step=0,
            action=action("main_workflow", {"status": "options_required"}),
            relative_url="/records/R1",
        )
        wm.set_available_skills(
            wm.visible_skill_names, {"commit_record", "choose_fields"}
        )
        self.assertNotIn("commit_record", wm.last_recommended_skills)
        self.assertNotIn("choose_fields", wm.last_recommended_skills)
        self.assertNotIn("hidden_reader", wm.last_recommended_skills)
        self.assertIn("disabled", wm.last_recommendation_rejections.values())
        self.assertNotIn("commit_record", wm.format_prompt_block())

    def test_rl_failure_features_reset_after_success_and_logs_include_rejections(self):
        wm = memory()
        wm.observe_action(
            step=0,
            action=action("main_workflow", {"status": "options_required"}),
            relative_url="/records/R1",
        )
        features = wm.to_rl_features(step=0, current_url="/records/R1")
        self.assertEqual(features["last_skill_is_composite"], 1)
        self.assertEqual(features["last_failure_is_needs_followup"], 1)
        self.assertEqual(features["last_failure_is_filter_miss"], 0)
        self.assertIn("recommendation_rejections", wm.events[-1])
        self.assertIn("skill_catalog", wm.to_dict())
        wm.observe_action(
            step=1,
            action=action("choose_fields", {"outcome": "success"}),
            relative_url="/records/R1",
        )
        features = wm.to_rl_features(step=1, current_url="/records/R1")
        self.assertEqual(features["last_failure_is_needs_followup"], 0)
        self.assertEqual(features["last_skill_is_composite"], 0)

    def test_policy_contains_no_site_specific_skill_names(self):
        for path in (
            "skillweaver/execution/working_memory.py",
            "skillweaver/exploration/loop_guard.py",
        ):
            text = Path(path).read_text()
            for forbidden in (
                "prim_search_products",
                "prim_open_search_result",
                "prim_press_option",
            ):
                self.assertNotIn(forbidden, text)


class CatalogExecutionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_attempt_task_passes_catalog_visibility_and_page_evidence_to_memory(
        self,
    ):
        import json
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from skillweaver.attempt_task import attempt_task

        code = '''async def read_current(page):
    """Read current record.
    Layer: atomic
    Capability: read
    """
    return {"outcome": "success"}

async def select_values(page):
    """Select form values.
    Layer: atomic
    Capability: stage
    """
    return {"outcome": "success"}

async def workflow(page):
    """Inspect a record.
    Layer: composite
    Capability: read
    """
    return await read_current(page)
'''
        kb = KnowledgeBase(code=code)
        for fn in kb.get_functions(force_return_all=True):
            kb.metadata["functions"][fn["name"]] = {"test_count": 1}
        visible = [f for f in kb.get_functions() if f["name"] == "workflow"]
        page = SimpleNamespace(
            wait_for_load_state=AsyncMock(), url="http://example.test/records/R1"
        )
        states = [
            SimpleNamespace(
                url=page.url,
                relative_url="/records/R1",
                title="Record",
                screenshot=None,
                get_axtree_string=lambda: "Record overview",
                save=lambda *args: None,
            ),
            SimpleNamespace(
                url=page.url,
                relative_url="/records/R1",
                title="Record",
                screenshot=None,
                get_axtree_string=lambda: "Record details combobox Category",
                save=lambda *args: None,
            ),
        ]
        browser = SimpleNamespace(
            active_page=page, observe=AsyncMock(side_effect=states)
        )
        lm = AsyncMock(
            return_value={
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "name": "workflow",
                        "arguments": {},
                        "raw_arguments": "{}",
                    }
                ],
            }
        )
        lm.image_url_content_piece = lambda image: {"type": "text", "text": "image"}
        outcome = {
            "output": {"status": "options_required", "id": "R1"},
            "exception": None,
            "stdout": "",
            "warnings": [],
            "recovery_results": [],
        }
        with tempfile.TemporaryDirectory() as directory, patch(
            "skillweaver.attempt_task.create_skill_library_prompt",
            new=AsyncMock(return_value=(visible, "", "retrieved")),
        ), patch(
            "skillweaver.agent.codegen_do", new=AsyncMock(return_value=outcome)
        ), patch(
            "skillweaver.attempt_task.codegen_trajectory_to_string",
            return_value="trajectory",
        ):
            _, actions = await attempt_task(
                browser,
                lm,
                {"type": "prod", "task": "Update the record and submit"},
                max_steps=1,
                knowledge_base=kb,
                store_dir=directory,
                execution_mode="function_calling",
            )
            snapshot = actions[0]["working_memory_snapshot"]
            self.assertEqual(snapshot["failure_category"], "needs_followup")
            self.assertTrue(snapshot["page_changed"])
            self.assertIn("select_values", snapshot["recommended_skills"])
            self.assertEqual(
                snapshot["rl_features"]["last_failure_is_needs_followup"], 1
            )
            memory_log = json.loads(Path(directory, "working_memory.json").read_text())
            self.assertEqual(
                set(memory_log["skill_catalog"]),
                {"workflow", "read_current", "select_values"},
            )
            self.assertEqual(
                set(memory_log["visible_skill_names"]),
                {"workflow", "read_current", "select_values"},
            )
            self.assertEqual(
                memory_log["skill_catalog"]["workflow"]["dependencies"],
                ["read_current"],
            )
            prediction = json.loads(
                Path(directory, "relevant_function_prediction.json").read_text()
            )
            self.assertIn("select_values", prediction["skill_catalog"])


class PageAndBatchEvidenceTests(unittest.TestCase):
    def test_explicit_route_precondition_beats_unknown_url_heuristic(self):
        index = SkillCatalog(
            [SkillProfile("configure", "atomic", "stage", page_patterns=("/settings",))]
        )
        result = index.recommend(
            failed_skill="raw_playwright",
            category="locator_or_env",
            visible={"configure"},
            disabled=set(),
            cooldown=set(),
            url="/settings",
            required_capability="commit",
        )
        self.assertEqual(result.skills, ["configure"])

    def test_followup_receipt_does_not_override_observed_home_or_search_page(self):
        index = SkillCatalog(
            [
                SkillProfile("configure", "atomic", "stage"),
                SkillProfile("submit", "atomic", "commit"),
            ]
        )
        for url in ("/", "/search?query=x"):
            result = index.recommend(
                failed_skill="workflow",
                category="needs_followup",
                visible={"configure", "submit"},
                disabled=set(),
                cooldown=set(),
                url=url,
                required_capability="commit",
            )
            self.assertEqual(result.skills, [])
            self.assertEqual(
                result.rejected["submit"], "page_state_not_grounded_for_followup"
            )

    def test_partial_batch_argument_error_does_not_penalize_successful_prefix(self):
        wm = memory()
        res = {
            "output": {
                "steps": [
                    {
                        "index": 0,
                        "skill_name": "choose_fields",
                        "receipt_class": "success",
                        "result": {"output": {"outcome": "success"}, "exception": None},
                    }
                ]
            },
            "exception": None,
        }
        a = {
            "tool_calls": [
                {
                    "name": "run_skill_sequence",
                    "arguments": {
                        "steps": [{"skill_name": "choose_fields", "arguments": {}}]
                    },
                }
            ],
            "tool_results": [
                {
                    "name": "run_skill_sequence",
                    "execution_result": res,
                    "validation_error": "Invalid remaining step",
                }
            ],
            "result": res,
        }
        update = wm.observe_action(step=0, action=a, relative_url="/records/R1")
        self.assertEqual(update.failure_category, "arg_error")
        self.assertEqual(update.primary_skill, "run_skill_sequence")
        self.assertEqual(wm.skill_total_failures.get("choose_fields", 0), 0)
        self.assertFalse(update.active_cooldowns)
