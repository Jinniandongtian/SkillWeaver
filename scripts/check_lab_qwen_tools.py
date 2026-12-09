"""Check native OpenAI tool calls and tool-result history without executing skills.

Usage: .venv/bin/python scripts/check_lab_qwen_tools.py --output /tmp/lab-tools.json
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request
from pathlib import Path


def run_checks(base_url: str, model: str) -> list[dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    records = []

    def request(label, messages, tools, expected_name, expected_args):
        payload = dict(model=model, messages=messages, tools=tools,
                       tool_choice='required', parallel_tool_calls=False,
                       temperature=0, max_tokens=256)
        started = time.monotonic()
        req = urllib.request.Request(base_url.rstrip('/') + '/chat/completions',
                                     data=json.dumps(payload).encode(),
                                     headers={'Content-Type': 'application/json'})
        with opener.open(req, timeout=45) as response:
            result = json.load(response)
        records.append({'check': label, 'elapsed_s': round(time.monotonic()-started, 3),
                        'response': result})
        message = result['choices'][0]['message']
        calls = message.get('tool_calls') or []
        if len(calls) != 1:
            raise RuntimeError(f'{label}: expected one native tool_call; received {message!r}')
        call = calls[0]
        if not call.get('id') or call['function']['name'] != expected_name:
            raise RuntimeError(f'{label}: invalid tool identity: {call!r}')
        if json.loads(call['function']['arguments']) != expected_args:
            raise RuntimeError(f'{label}: incorrect arguments: {call!r}')
        print(f"PASS {label}: {call['function']['name']} ({records[-1]['elapsed_s']}s)")
        return message, call

    tools = [{'type': 'function', 'function': {
        'name': 'health_check', 'description': 'Record the requested value.',
        'parameters': {'type': 'object', 'properties': {'value': {'type': 'string'}},
                       'required': ['value'], 'additionalProperties': False}}}]
    messages = [{'role': 'user', 'content': 'Call health_check with value OK.'}]
    message, call = request('single_call', messages, tools, 'health_check', {'value': 'OK'})
    messages.extend([
        {'role': 'assistant', 'content': message.get('content') or '', 'tool_calls': message['tool_calls']},
        {'role': 'tool', 'tool_call_id': call['id'], 'content': '{"status":"ok"}'},
        {'role': 'user', 'content': 'Now call health_check with value SECOND.'},
    ])
    request('tool_result_history', messages, tools, 'health_check', {'value': 'SECOND'})
    batch_tools = [{'type': 'function', 'function': {
        'name': 'run_skill_sequence', 'description': 'Run the requested steps in order.',
        'parameters': {'type': 'object', 'properties': {'steps': {'type': 'array',
            'items': {'type': 'object', 'properties': {
                'skill': {'type': 'string', 'enum': ['choose_option', 'submit']},
                'arguments': {'type': 'object', 'properties': {'value': {'type': 'string'}},
                              'required': ['value'], 'additionalProperties': False}},
                'required': ['skill', 'arguments'], 'additionalProperties': False},
            'minItems': 2, 'maxItems': 2}}, 'required': ['steps'], 'additionalProperties': False}}}]
    request('batch_arguments', [{'role': 'user', 'content':
        'Use run_skill_sequence: first choose_option with value Small, then submit with value Buy.'}],
        batch_tools, 'run_skill_sequence', {'steps': [
            {'skill': 'choose_option', 'arguments': {'value': 'Small'}},
            {'skill': 'submit', 'arguments': {'value': 'Buy'}}]})
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:18087/v1')
    parser.add_argument('--model', default='Qwen/Qwen2.5-Coder-7B-Instruct')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    records = run_checks(args.base_url, args.model)
    if args.output:
        args.output.write_text(json.dumps(records, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
