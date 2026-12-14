"""Exercise 6.3 defaults offline, including upgrades with outstanding work."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from codex_bridge import codex_app_submitter as desktop
from codex_bridge.model_allocator import allocate_task_model, decide_model
from codex_hub.device_capabilities import save_device_capabilities
from codex_hub.model_catalog import LEGACY_PREFERENCES, MODEL_GUIDANCE
from codex_hub.model_policy import save_policy, select_model
from test_agents import token_headers
from test_model_policy import setup_team


def astra(*levels):
    return {'model': 'gpt-6.3-astra', 'supportedReasoningEfforts': [
        {'reasoningEffort': e} for e in (levels or ('medium', 'high', 'xhigh', 'max', 'ultra'))]}


@pytest.mark.parametrize('role,title,level', [
    ('controller', '查看目前进度', 'medium'),
    ('controller', '协调跨批次验收', 'high'),
    ('controller', '诊断参考冲突', 'xhigh'),
    ('controller', '排查重大故障', 'max'),
    ('worker', '常规开发', 'high'),
    ('worker', '青铜记第一集 · FX首批制作', 'xhigh'),
])
def test_prefer_63_by_work(repo, settings, role, title, level):
    _, device, _, controller, worker, models = setup_team(repo, settings)
    save_device_capabilities(settings.data_dir, device['id'], {'codex': {'models': models + [astra()]}})
    agent = controller if role == 'controller' else worker
    choice = select_model(repo.connection, agent, settings.data_dir, task={'title': title})
    assert (choice['model'], choice['reasoning_effort']) == ('gpt-6.3-astra', level)


def test_catalog_limits_manual_override_and_frozen_choice(client, repo, settings):
    project, device, _, controller, worker, models = setup_team(repo, settings)
    headers = token_headers(repo, device)

    def plan(agent):
        task = repo.create_task(project['id'], '复杂架构设计', assigned_agent_id=agent['id'])
        return f"/api/projects/{project['slug']}/tasks/{task['id']}/model-plan"

    old = plan(controller)
    frozen = client.get(old, headers=headers).json()['selection']
    assert frozen['model'] == 'gpt-6-astra'
    save_device_capabilities(settings.data_dir, device['id'], {'codex': {'models': models + [astra('high', 'xhigh')]}})
    assert client.get(old, headers=headers).json()['selection'] == frozen
    current = client.get(plan(controller), headers=headers).json()['selection']
    assert (current['model'], current['reasoning_effort']) == ('gpt-6.3-astra', 'xhigh')
    assert client.get(plan(worker), headers=headers).json()['preferences'] == [MODEL_GUIDANCE]
    save_policy(repo.connection, controller, settings.data_dir, mode='manual',
                model='gpt-6-sol', reasoning_effort='high')
    manual = client.get(plan(controller), headers=headers).json()['selection']
    assert (manual['model'], manual['source']) == ('gpt-6-sol', 'user')


def test_planner_uses_63_and_advertised_efforts_only(tmp_path):
    cli = tmp_path / 'codex.exe'
    cli.touch()
    context = {'models': [{**astra(), 'model': 'gpt-6-astra'}, astra('high', 'xhigh', 'ultra')],
               'preferences': LEGACY_PREFERENCES}
    choice = {'model': 'gpt-6.3-astra', 'reasoning_effort': 'xhigh', 'reason': '制作批次'}

    def run(command, **kwargs):
        assert command[command.index('--model') + 1] == 'gpt-6.3-astra'
        assert 'model_reasoning_effort="high"' in command
        assert MODEL_GUIDANCE in kwargs['input'] and 'GPT-5.6' not in kwargs['input']
        schema = Path(command[command.index('--output-schema') + 1])
        props = json.loads(schema.read_text(encoding='utf-8'))['properties']
        assert props['model']['enum'] == ['gpt-6.3-astra']
        assert props['reasoning_effort']['enum'] == ['high', 'xhigh']
        Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(choice), encoding='utf-8')
        return SimpleNamespace(returncode=0)

    assert decide_model(SimpleNamespace(codex_cli_path=cli), context, SimpleNamespace(run=run)) == choice
    assert context['preferences'] == LEGACY_PREFERENCES


def test_guidance_upgrade_reuses_paid_plan(tmp_path):
    old = {**astra(), 'model': 'gpt-6-astra'}
    context = {'selection': None, 'models': [old], 'preferences': LEGACY_PREFERENCES, 'task': {'id': 9}}
    decision = {'model': old['model'], 'reasoning_effort': 'high', 'reason': '已规划'}

    def request(method, path, data=None):
        if method == 'GET':
            return context
        if len(context['models']) == 1:
            raise OSError('lost acknowledgement')
        return {'selection': data}

    client = SimpleNamespace(hub='https://example.invalid', _json=request)
    config = SimpleNamespace(codex_exec_output_dir=tmp_path)
    with pytest.raises(OSError):
        allocate_task_model(config, client, 'model-team', 9, decider=lambda *_: decision)
    context.update(models=[old, astra()], preferences=[MODEL_GUIDANCE])
    assert allocate_task_model(config, client, 'model-team', 9, decider=lambda *_: pytest.fail('replanned')) == decision


@pytest.mark.parametrize('model', ['GPT-6.3 Astra', 'GPT-6.3-Astra'])
def test_desktop_can_distinguish_model_and_effort(model):
    name = model + ' Extra High'
    assert desktop._runtime_option_name_matches(model, '6.3 Astra')
    assert desktop._codex_model_button_name_matches(name, desktop.codex_model_label('gpt-6.3-astra'))
    assert not desktop._codex_model_button_name_matches(name, '6 Astra')
    assert desktop._reasoning_button_name_matches(name, 'xhigh')
    assert not desktop._reasoning_button_name_matches(name, 'high')
