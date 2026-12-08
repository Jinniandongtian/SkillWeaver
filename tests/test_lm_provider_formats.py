from __future__ import annotations

import os
import unittest
import httpx
import openai
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skillweaver.lm import HF_QWEN_MODEL, _get_openai_client, completion_openai, get_openai_connection_config


def _client_with_response():
    response = SimpleNamespace(
        usage=SimpleNamespace(completion_tokens=1, prompt_tokens=1),
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content='{"ok": true}', tool_calls=None)
            )
        ],
    )
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    return client, create


class TestProviderResponseFormats(unittest.IsolatedAsyncioTestCase):
    async def test_siliconflow_insufficient_balance_does_not_retry(self):
        client, create = _client_with_response()
        response = httpx.Response(402, request=httpx.Request('POST', 'https://api.siliconflow.cn/v1/chat/completions'))
        create.side_effect = openai.APIStatusError('Insufficient balance', response=response, body={})
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(openai.APIStatusError):
                await completion_openai(client, 'Qwen/Qwen3.5-9B', [{'role': 'user', 'content': 'Hello'}])
        self.assertEqual(create.await_count, 1)

    async def test_siliconflow_isolated_credentials_and_text_json_request(self):
        with patch.dict(os.environ, {'SILICONFLOW_API_KEY': 'sf-test', 'OPENAI_API_KEY': 'other', 'TEXT_ONLY_MODE': '0'}, clear=True):
            self.assertEqual(get_openai_connection_config('Qwen/Qwen3.5-9B'), ('https://api.siliconflow.cn/v1', 'sf-test'))
            client, create = _client_with_response()
            schema = {'name': 'result', 'schema': {'type': 'object', 'required': ['ok']}}
            result = await completion_openai(client, 'Qwen/Qwen3.5-9B', [{'role': 'user', 'content': [
                {'type': 'text', 'text': 'Return JSON.'},
                {'type': 'image_url', 'image_url': {'url': 'unused'}},
            ]}], json_schema=schema)
            request = create.await_args.kwargs
            self.assertEqual(result, {'ok': True})
            self.assertEqual(request['response_format'], {'type': 'json_schema', 'json_schema': schema})
            self.assertFalse(request['extra_body']['enable_thinking'])
            self.assertNotIn('image_url', str(request['messages']))
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'other'}, clear=True):
            with self.assertRaisesRegex(ValueError, 'SILICONFLOW_API_KEY'):
                _get_openai_client('Qwen/Qwen3.5-9B')

    async def test_siliconflow_json_schema_falls_back_to_json_object_on_400(self):
        client, create = _client_with_response()
        ok_resp = create.return_value
        req = httpx.Request('POST', 'https://api.siliconflow.cn/v1/chat/completions')
        err_resp = httpx.Response(400, request=req, text='{"error":"json_schema not supported"}')
        bad_err = openai.BadRequestError('json_schema not supported', response=err_resp, body=None)
        create.side_effect = [bad_err, ok_resp]
        schema = {'name': 'result', 'schema': {'type': 'object', 'required': ['ok']}}
        with patch.dict(os.environ, {'SILICONFLOW_API_KEY': 'sf-test'}, clear=True):
            result = await completion_openai(client, 'Qwen/Qwen3.5-9B', [{'role': 'user', 'content': 'Return JSON.'}], json_schema=schema)
        self.assertEqual(result, {'ok': True})
        self.assertEqual(create.await_count, 2)
        self.assertEqual(create.await_args_list[0].kwargs['response_format']['type'], 'json_schema')
        self.assertEqual(create.await_args_list[1].kwargs['response_format'], {'type': 'json_object'})

    def test_huggingface_settings_are_independent(self):
        with patch.dict(os.environ, {
            "HUGGINGFACE_BASE_URL": "https://example.endpoints.huggingface.cloud/v1",
            "HF_TOKEN": "hf-test-token",
            "OPENAI_BASE_URL": "https://other.example/v1",
            "OPENAI_API_KEY": "other-key",
        }, clear=True):
            self.assertEqual(get_openai_connection_config(HF_QWEN_MODEL), (
                "https://example.endpoints.huggingface.cloud/v1", "hf-test-token",
            ))

        with patch.dict(os.environ, {"OPENAI_API_KEY": "other-key"}, clear=True):
            self.assertEqual(get_openai_connection_config(HF_QWEN_MODEL), (None, None))
            with self.assertRaisesRegex(ValueError, "HUGGINGFACE_BASE_URL"):
                _get_openai_client(HF_QWEN_MODEL)

    async def test_huggingface_strips_images_and_parses_schema_prompt(self):
        client, create = _client_with_response()
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "Return the result."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,test"}},
        ]}]
        schema = {"name": "result", "schema": {
            "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
        }}
        with patch.dict(os.environ, {"TEXT_ONLY_MODE": "0", "HUGGINGFACE_SERVED_MODEL": "tgi"}, clear=True):
            result = await completion_openai(client, HF_QWEN_MODEL, messages, json_schema=schema)
        request = create.await_args.kwargs
        self.assertEqual(result, {"ok": True})
        self.assertEqual(request["model"], "tgi")
        self.assertNotIn("response_format", request)
        self.assertIn("JSON Schema", request["messages"][0]["content"])
        self.assertNotIn("image_url", str(request["messages"]))
        self.assertEqual(len(messages[0]["content"]), 2)

    async def test_huggingface_missing_required_json_field_retries(self):
        client, create = _client_with_response()
        response = create.return_value
        response.choices[0].message.content = '{"wrong": true}'
        schema = {"name": "result", "schema": {"type": "object", "required": ["ok"]}}
        with patch.dict(os.environ, {}, clear=True), patch("skillweaver.lm.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(ValueError, "missing required schema keys"):
                await completion_openai(client, HF_QWEN_MODEL, [{"role": "user", "content": "Return JSON."}], json_schema=schema)
        self.assertEqual(create.await_count, 5)

    def test_provider_specific_settings_take_precedence(self):
        env = {
            "DEEPSEEKER_API_KEY": "deepseek-key",
            "DEEPSEEKER_BASE_URL": "https://api.deepseek.com",
            "ZHIPU_API_KEY": "zhipu-key",
            "ZHIPU_BASE_URL": "https://open.bigmodel.cn/api/paas/v4/",
            "OPENAI_API_KEY": "generic-key",
            "OPENAI_BASE_URL": "https://generic.example/v1",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                get_openai_connection_config("deepseek-chat"),
                ("https://api.deepseek.com", "deepseek-key"),
            )
            self.assertEqual(
                get_openai_connection_config("glm-4.5-air"),
                ("https://open.bigmodel.cn/api/paas/v4/", "zhipu-key"),
            )

    def test_legacy_openai_settings_are_fallback(self):
        env = {
            "OPENAI_API_KEY": "generic-key",
            "OPENAI_BASE_URL": "https://generic.example/v1",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                get_openai_connection_config("deepseek-chat"),
                ("https://generic.example/v1", "generic-key"),
            )

    def test_deepseek_short_prefix_alias(self):
        env = {
            "DEEPSEEK_API_KEY": "deepseek-key",
            "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                get_openai_connection_config("deepseek-chat"),
                ("https://api.deepseek.com", "deepseek-key"),
            )

    async def test_deepseek_uses_native_json_schema(self):
        client, create = _client_with_response()
        messages = [{"role": "system", "content": "Return JSON."}]
        schema = {
            "name": "output_json",
            "strict": True,
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        }

        with patch.dict(
            os.environ,
            {
                "DEEPSEEKER_BASE_URL": "https://api.deepseek.com",
                "DEEPSEEKER_API_KEY": "test-key",
                "OPENAI_BASE_URL": "https://open.bigmodel.cn/api/paas/v4/",
            },
            clear=True,
        ):
            result = await completion_openai(
                client,
                "deepseek-chat",
                messages,
                json_schema=schema,
            )

        request = create.await_args.kwargs
        self.assertEqual(
            request["response_format"],
            {"type": "json_schema", "json_schema": schema},
        )
        self.assertEqual(request["messages"], messages)
        self.assertEqual(result, {"ok": True})

    async def test_zhipu_keeps_json_object_fallback(self):
        client, create = _client_with_response()
        schema = {
            "name": "output_json",
            "strict": True,
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        }

        with patch.dict(
            os.environ,
            {
                "ZHIPU_BASE_URL": "https://open.bigmodel.cn/api/paas/v4/",
                "ZHIPU_API_KEY": "test-key",
                "OPENAI_BASE_URL": "https://api.deepseek.com",
            },
            clear=True,
        ):
            await completion_openai(
                client,
                "glm-4.5-air",
                [{"role": "system", "content": "Return JSON."}],
                json_schema=schema,
            )

        request = create.await_args.kwargs
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertIn("JSON Schema", request["messages"][0]["content"])

    async def test_huggingface_local_llamacpp_sends_json_schema_response_format(self):
        client, create = _client_with_response()
        schema = {
            "name": "output_json",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
        }
        with patch.dict(
            os.environ,
            {
                "HUGGINGFACE_BASE_URL": "http://127.0.0.1:18087/v1",
                "HF_TOKEN": "local",
                "HUGGINGFACE_QUANTIZATION": "Q4_K_M",
            },
            clear=True,
        ):
            result = await completion_openai(
                client,
                HF_QWEN_MODEL,
                [{"role": "user", "content": "Return JSON."}],
                json_schema=schema,
            )
        request = create.await_args.kwargs
        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            request["response_format"],
            {"type": "json_schema", "json_schema": schema},
        )

    async def test_huggingface_local_llamacpp_falls_back_if_400_response_format(self):
        import httpx
        import openai as _openai

        client, create = _client_with_response()
        ok_resp = create.return_value
        req = httpx.Request("POST", "http://127.0.0.1:18087/v1/chat/completions")
        err_resp = httpx.Response(400, request=req, text='{"error":"unsupported response_format"}')
        bad_err = _openai.BadRequestError("unsupported response_format", response=err_resp, body=None)
        create.side_effect = [bad_err, ok_resp]

        schema = {
            "name": "output_json",
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        }
        with patch.dict(
            os.environ,
            {"HUGGINGFACE_BASE_URL": "http://127.0.0.1:18087/v1", "HF_TOKEN": "local"},
            clear=True,
        ):
            result = await completion_openai(
                client,
                HF_QWEN_MODEL,
                [{"role": "user", "content": "Return JSON."}],
                json_schema=schema,
            )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(create.await_count, 2)
        self.assertIn("response_format", create.await_args_list[0].kwargs)
        self.assertNotIn("response_format", create.await_args_list[1].kwargs)
