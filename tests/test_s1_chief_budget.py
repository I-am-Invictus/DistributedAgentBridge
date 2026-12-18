import io
import json
from pathlib import Path
import runpy

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


def test_gateway_can_disable_thinking_without_increasing_token_limit():
    gateway = runpy.run_path(str(SCRIPTS / 's1-inference-proxy.py'))
    body = {'model': 'local', 'messages': [{'role': 'user', 'content': 'test'}], 'max_tokens': 8192}
    encoded = json.dumps(body).encode()
    regular = json.loads(gateway['chat_body'](encoded, {'local'}))
    assert regular['max_tokens'] == 8192
    assert 'chat_template_kwargs' not in regular
    direct = json.loads(gateway['chat_body'](encoded, {'local'}, no_thinking=True))
    assert direct['max_tokens'] == 4096
    assert direct['chat_template_kwargs'] == {'enable_thinking': False}
    assert direct['response_format'] == {'type': 'json_object'}
    assert 'response_format' not in regular
    with pytest.raises(ValueError, match='unsupported chat request'):
        gateway['chat_body'](json.dumps({**body, 'chat_template_kwargs': {'enable_thinking': True}}), {'local'})


def test_runner_does_not_accept_partial_action_at_output_limit():
    runner = runpy.run_path(str(SCRIPTS / 's1-exec-runner.py'))
    events = io.BytesIO(b'{"type":"step_start"}\n'
                        b'{"type":"text","part":{"id":"1","text":"{partial action"}}\n'
                        b'{"type":"step_finish","part":{"reason":"length"}}\n')
    with pytest.raises(ValueError, match='model output token limit reached'):
        runner['final_text'](events)


def test_runner_preserves_bounded_text_before_terminal_tool_step():
    runner = runpy.run_path(str(SCRIPTS / 's1-exec-runner.py'))
    events = io.BytesIO(b'{"type":"step_start"}\n'
                        b'{"type":"text","part":{"id":"1","text":"{\\"version\\":1,\\"kind\\":\\"reply\\",\\"payload\\":{\\"message\\":\\"ok\\"}}"}}\n'
                        b'{"type":"step_finish","part":{"reason":"stop"}}\n'
                        b'{"type":"step_start"}\n'
                        b'{"type":"tool_use","part":{"id":"2"}}\n'
                        b'{"type":"step_finish","part":{"reason":"stop"}}\n')
    assert runner['final_text'](events) == b'{"version":1,"kind":"reply","payload":{"message":"ok"}}'


def test_runner_preserves_last_text_when_opencode_ends_between_steps():
    runner = runpy.run_path(str(SCRIPTS / 's1-exec-runner.py'))
    events = io.BytesIO(b'{"type":"step_start"}\n'
                        b'{"type":"text","part":{"id":"1","text":"{\\"version\\":1,\\"kind\\":\\"reply\\",\\"payload\\":{\\"message\\":\\"ok\\"}}"}}\n'
                        b'{"type":"step_start"}\n')
    assert runner['final_text'](events) == b'{"version":1,"kind":"reply","payload":{"message":"ok"}}'
