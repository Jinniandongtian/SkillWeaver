"""Deployment upload integrity and native-tool protocol verification."""
import base64
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.lab_qwen7b import sync_file
from scripts.check_lab_qwen_tools import run_checks


class LabQwenDeploymentTests(unittest.TestCase):
    def test_upload_preserves_utf8_template_bytes_with_short_windows_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'qwen25_coder_tools.jinja'
            data = ("中文\n{{ tools | tojson }}\n" * 90).encode()
            path.write_bytes(data)
            with patch('scripts.lab_qwen7b.subprocess.run') as run:
                sync_file(['ssh', '-n'], 'lab', path)
            commands = [base64.b64decode(c.args[0][-1]).decode('utf-16-le')
                        for c in run.call_args_list]
            parts = [re.search(r"script-upload.b64'\),'([^']*)'", c).group(1)
                     for c in commands[:-1]]
            self.assertEqual(base64.b64decode(''.join(parts)), data)
            self.assertIn('WriteAllText', commands[0])
            self.assertTrue(all('AppendAllText' in c for c in commands[1:-1]))
            self.assertIn("'qwen25_coder_tools.jinja'", commands[-1])
            self.assertTrue(all(len(c.args[0][-1]) < 8000 for c in run.call_args_list))

    def test_smoke_check_rejects_text_that_looks_like_a_tool_call(self):
        body = {'choices': [{'message': {'content': '<tool_call>{"name":"health_check"}</tool_call>'}}]}
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(body).encode())
        with patch('scripts.check_lab_qwen_tools.urllib.request.build_opener', return_value=opener):
            with self.assertRaisesRegex(RuntimeError, 'native tool_call'):
                run_checks('http://lab/v1', 'model')
        self.assertEqual(opener.open.call_count, 1)

    def test_smoke_checks_keep_real_tool_ids_and_validate_nested_batch_arguments(self):
        calls = [('health_check', {'value': 'OK'}), ('health_check', {'value': 'SECOND'}),
                 ('run_skill_sequence', {'steps': [
                     {'skill': 'choose_option', 'arguments': {'value': 'Small'}},
                     {'skill': 'submit', 'arguments': {'value': 'Buy'}}]})]
        payloads = []
        def respond(request, timeout):
            payloads.append(json.loads(request.data))
            name, args = calls[len(payloads)-1]
            body = {'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': f'call-{len(payloads)}', 'type': 'function',
                 'function': {'name': name, 'arguments': json.dumps(args)}}]}}]}
            return io.BytesIO(json.dumps(body).encode())
        opener = Mock()
        opener.open.side_effect = respond
        with patch('scripts.check_lab_qwen_tools.urllib.request.build_opener', return_value=opener):
            results = run_checks('http://lab/v1', 'model')
        self.assertEqual(len(results), 3)
        self.assertEqual(payloads[1]['messages'][2]['tool_call_id'], 'call-1')
        self.assertTrue(all(p['tool_choice'] == 'required' for p in payloads))
        self.assertTrue(all(p['max_tokens'] == 256 for p in payloads))
