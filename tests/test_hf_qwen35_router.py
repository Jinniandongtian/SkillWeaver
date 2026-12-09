"""HF Router Qwen3.5 must stay isolated from SiliconFlow and dedicated HF endpoints."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import openai

from skillweaver.lm import (
    HF_QWEN35_MODEL,
    _get_openai_client,
    completion_openai,
    get_openai_connection_config,
)


def mock_client():
    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content='{"ok":true}', tool_calls=None)
            )
        ],
    )
    create = AsyncMock(return_value=response)
    return (
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
        create,
    )


class HFQwen35RouterTests(unittest.IsolatedAsyncioTestCase):
    def test_router_ignores_old_hf_endpoint_and_other_provider_credentials(self):
        with patch.dict(
            os.environ,
            {
                "HF_TOKEN": "hf-test",
                "HUGGINGFACE_BASE_URL": "http://localhost:9999/v1",
                "HUGGINGFACE_SERVED_MODEL": "tgi",
                "SILICONFLOW_API_KEY": "sf-test",
                "OPENAI_API_KEY": "other",
            },
            clear=True,
        ):
            self.assertEqual(
                get_openai_connection_config(HF_QWEN35_MODEL),
                ("https://router.huggingface.co/v1", "hf-test"),
            )
            self.assertEqual(
                get_openai_connection_config("Qwen/Qwen3.5-9B")[1], "sf-test"
            )
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "other", "SILICONFLOW_API_KEY": "sf-test"},
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "HF_TOKEN"):
                _get_openai_client(HF_QWEN35_MODEL)

    async def test_client_uses_hf_router_even_when_azure_is_enabled(self):
        with patch.dict(
            os.environ, {"HF_TOKEN": "hf-test", "AZURE_OPENAI": "1"}, clear=True
        ):
            client = _get_openai_client(HF_QWEN35_MODEL)
            self.assertEqual(str(client.base_url), "https://router.huggingface.co/v1/")
            await client.close()

    async def test_provider_suffix_and_images_survive_request(self):
        client, create = mock_client()
        with patch.dict(
            os.environ,
            {"TEXT_ONLY_MODE": "0", "HUGGINGFACE_SERVED_MODEL": "tgi"},
            clear=True,
        ):
            await completion_openai(
                client,
                HF_QWEN35_MODEL,
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Describe image"},
                            {"type": "image_url", "image_url": {"url": "image"}},
                        ],
                    }
                ],
            )
        request = create.await_args.kwargs
        self.assertEqual(request["model"], HF_QWEN35_MODEL)
        self.assertIn("image_url", str(request["messages"]))
        self.assertNotIn("response_format", request)
        self.assertNotIn(
            "extra_body", request
        )  # No SiliconFlow-specific switches leak.

    async def test_native_tools_preserve_id_and_skip_response_format(self):
        client, create = mock_client()
        create.return_value.choices[0].message.tool_calls = [
            SimpleNamespace(
                id="hf-call", function=SimpleNamespace(name="check", arguments="{}")
            )
        ]
        result = await completion_openai(
            client,
            HF_QWEN35_MODEL,
            [],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "check",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            return_tool_calls_raw=True,
        )
        self.assertEqual(result["tool_calls"][0]["id"], "hf-call")
        self.assertNotIn("response_format", create.await_args.kwargs)
        self.assertEqual(create.await_args.kwargs["tool_choice"], "required")
        self.assertFalse(create.await_args.kwargs["parallel_tool_calls"])

    async def test_schema_400_falls_back_to_json_object_with_schema_hint(self):
        client, create = mock_client()
        response = httpx.Response(
            400,
            request=httpx.Request(
                "POST", "https://router.huggingface.co/v1/chat/completions"
            ),
        )
        create.side_effect = [
            openai.BadRequestError(
                "json_schema response_format unsupported", response=response, body=None
            ),
            create.return_value,
        ]
        schema = {"name": "result", "schema": {"type": "object", "required": ["ok"]}}
        result = await completion_openai(
            client,
            HF_QWEN35_MODEL,
            [{"role": "user", "content": "Return JSON"}],
            json_schema=schema,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(
            create.await_args.kwargs["response_format"], {"type": "json_object"}
        )
        self.assertIn("JSON Schema", str(create.await_args.kwargs["messages"]))

    async def test_auth_and_credit_errors_fail_without_repeated_requests(self):
        for status in (401, 402, 403, 404):
            client, create = mock_client()
            response = httpx.Response(
                status,
                request=httpx.Request(
                    "POST", "https://router.huggingface.co/v1/chat/completions"
                ),
            )
            create.side_effect = openai.APIStatusError(
                "Access error", response=response, body=None
            )
            with self.assertRaises(openai.APIStatusError):
                await completion_openai(client, HF_QWEN35_MODEL, [])
            self.assertEqual(create.await_count, 1)

    def test_dashboard_lists_hf_and_siliconflow_as_distinct_choices(self):
        import dashboard.app as dashboard

        with patch.dict(
            os.environ,
            {
                "HF_TOKEN": "hf-test",
                "SILICONFLOW_API_KEY": "sf-test",
                "DEFAULT_LM_NAME": HF_QWEN35_MODEL,
            },
            clear=True,
        ), patch.object(dashboard.dotenv, "load_dotenv"):
            data = dashboard.api_models()
        by_id = {m["id"]: m for m in data["models"]}
        self.assertEqual(by_id[HF_QWEN35_MODEL]["provider"], "huggingface")
        self.assertEqual(by_id["Qwen/Qwen3.5-9B"]["provider"], "siliconflow")
        self.assertEqual(data["default_model"], HF_QWEN35_MODEL)
