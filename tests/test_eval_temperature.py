import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from dashboard.app import StartJobRequest, app
from skillweaver.lm import LM, completion_openai, resolve_lm_temperature


class EvalTemperatureTests(unittest.IsolatedAsyncioTestCase):
    def test_both_dashboard_benchmarks_forward_zero_and_fractional_values(self):
        client = TestClient(app)
        for job_type in ("eval", "eval_webshop"):
            for temperature in (0, 0.65, 2):
                with self.subTest(job_type=job_type, temperature=temperature), patch(
                    "dashboard.app.job_manager.start", return_value={"running": True}
                ) as start:
                    response = client.post(
                        "/api/jobs/start",
                        json={
                            "job_type": job_type,
                            "temperature": temperature,
                            "out_name": "eval_temperature_test",
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    command = start.call_args.args[1]
                    self.assertEqual(
                        float(command[command.index("--temperature") + 1]), temperature
                    )
        with patch(
            "dashboard.app.job_manager.start", return_value={"running": True}
        ) as start:
            response = client.post("/api/jobs/start", json={"job_type": "eval"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("--temperature", start.call_args.args[1])

    def test_out_of_range_values_never_start_an_evaluation(self):
        client = TestClient(app)
        with patch("dashboard.app.job_manager.start") as start:
            for value in (-0.1, 2.1, "invalid"):
                response = client.post(
                    "/api/jobs/start",
                    json={"job_type": "eval_webshop", "temperature": value},
                )
                self.assertEqual(response.status_code, 422)
            start.assert_not_called()
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValidationError):
                StartJobRequest(job_type="eval", temperature=value)

    async def test_explicit_zero_overrides_env_in_actual_lm_request(self):
        response = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="OK", tool_calls=None))
            ],
        )
        create = AsyncMock(return_value=response)
        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        with patch.dict(os.environ, {"LM_TEMPERATURE": "1.2"}):
            self.assertEqual(resolve_lm_temperature(0), 0)
            self.assertEqual(resolve_lm_temperature(), 1.2)
            await completion_openai(
                client, "gpt-4o", [], args={"temperature": resolve_lm_temperature(0)}
            )
        self.assertEqual(create.await_args.kwargs["temperature"], 0)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(resolve_lm_temperature())
        for value in (-1, 3, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                resolve_lm_temperature(value)
