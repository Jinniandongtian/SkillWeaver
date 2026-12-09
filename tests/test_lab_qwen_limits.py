"""Local llama must terminate failed tool generations without retry storms."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import openai
from skillweaver.lm import HF_QWEN_MODEL, LocalModelResponseError, _get_openai_client, completion_openai

ENV = {'HUGGINGFACE_BASE_URL': 'http://127.0.0.1:18087/v1', 'HF_TOKEN': 'local'}
TOOLS = [{'type': 'function', 'function': {'name': 'check', 'parameters': {'type': 'object', 'properties': {}}}}]


def backend(*, reason='stop', calls=None):
    create = AsyncMock(return_value=SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=5, completion_tokens=8),
        choices=[SimpleNamespace(finish_reason=reason, message=SimpleNamespace(content='text', tool_calls=calls))],
    ))
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), create


class LabQwenLimitsTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_has_one_transport_attempt_and_explicit_timeout_wins(self):
        for override, expected in [({}, 180), ({'LM_TIMEOUT_SECONDS': '240'}, 240)]:
            with patch.dict(os.environ, {**ENV, **override}, clear=True):
                client = _get_openai_client(HF_QWEN_MODEL)
                self.assertEqual(client.max_retries, 0)
                self.assertEqual(client.timeout, expected)
                await client.close()

    async def test_caps_output_and_preserves_explicit_limit(self):
        for extra, expected in [({}, {'max_tokens': 1024}), ({'max_tokens': 60}, {'max_tokens': 60}), ({'max_completion_tokens': 80}, {'max_completion_tokens': 80})]:
            client, create = backend(calls=[SimpleNamespace(id='call1', function=SimpleNamespace(name='check', arguments='{}'))])
            with patch.dict(os.environ, ENV, clear=True):
                result = await completion_openai(client, HF_QWEN_MODEL, [], tools=TOOLS, args={**extra, 'return_tool_calls_raw': True})
            self.assertEqual(result['tool_calls'][0]['name'], 'check')
            for key, value in expected.items():
                self.assertEqual(create.await_args.kwargs[key], value)
            if 'max_completion_tokens' in extra:
                self.assertNotIn('max_tokens', create.await_args.kwargs)

    async def test_missing_and_truncated_calls_fail_once(self):
        for reason in ('stop', 'length'):
            client, create = backend(reason=reason)
            with patch.dict(os.environ, ENV, clear=True):
                with self.assertRaises(LocalModelResponseError):
                    await completion_openai(client, HF_QWEN_MODEL, [], tools=TOOLS)
            self.assertEqual(create.await_count, 1)

    async def test_timeout_is_not_retried_by_outer_loop(self):
        client, create = backend()
        create.side_effect = openai.APITimeoutError(request=httpx.Request('POST', ENV['HUGGINGFACE_BASE_URL']))
        with patch.dict(os.environ, ENV, clear=True):
            with self.assertRaises(openai.APITimeoutError):
                await completion_openai(client, HF_QWEN_MODEL, [], tools=TOOLS)
        self.assertEqual(create.await_count, 1)

    async def test_cap_can_be_configured_but_cannot_be_unlimited(self):
        for value in ('0', '-1'):
            client, create = backend()
            with patch.dict(os.environ, {**ENV, 'LAB_QWEN_MAX_OUTPUT_TOKENS': value}, clear=True):
                with self.assertRaises(ValueError):
                    await completion_openai(client, HF_QWEN_MODEL, [])
            create.assert_not_awaited()
        client, create = backend()
        with patch.dict(os.environ, {**ENV, 'LAB_QWEN_MAX_OUTPUT_TOKENS': '2048'}, clear=True):
            await completion_openai(client, HF_QWEN_MODEL, [])
        self.assertEqual(create.await_args.kwargs['max_tokens'], 2048)
