"""Dispatch upgrade regressions; synthetic tasks and no paid model requests."""
import copy
import json
from types import SimpleNamespace

import pytest

from codex_bridge.agent_runtime import AgentDecisionError
from codex_bridge.model_allocator import allocate_task_model
from codex_hub.agent_roles import previous_work, contract_hash
from codex_hub.handoffs import handoff_context
from codex_hub import completion_followups
from test_agent_roles import roles, delegate
from test_execution_leases import lease_task, start, RESULT
from test_handoffs import ask
from test_completion_followups import finish, summaries
from test_controller_capacity import hub, task as capacity_task, reserve, run as capacity_run, reject, visible


CHOICE = {'model': 'gpt-6-sol', 'reasoning_effort': 'medium', 'reason': '按范围选择实现模型'}


class PlanningClient:
    hub = 'https://synthetic.invalid/hub'

    def __init__(self):
        self.context = {'selection': None,
            'models': [{'model': CHOICE['model'], 'displayName': 'Model',
                        'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}]}],
            'task': {'id': 9, 'title': '独立工程任务'}, 'task_description': '修复按钮'}
        self.posts = []

    def _json(self, method, path, data=None):
        if method == 'GET':
            return copy.deepcopy(self.context)
        self.posts.append(data)
        return {'selection': data}


@pytest.mark.parametrize('change', ['catalog', 'task'])
def test_unresolved_model_plan_never_repeats_on_context_change(tmp_path, change):
    client = PlanningClient()
    config = SimpleNamespace(codex_exec_output_dir=tmp_path)
    calls = []

    def interrupted(*args):
        calls.append(True)
        raise AgentDecisionError('已尝试，付费结果不明')

    with pytest.raises(AgentDecisionError):
        allocate_task_model(config, client, 'upgrade', 9, decider=interrupted)
    if change == 'catalog':
        client.context['models'][0]['displayName'] = 'Updated display name'
    else:
        client.context['task_description'] += '，保留旧行为'
    with pytest.raises(AgentDecisionError):
        allocate_task_model(config, client, 'upgrade', 9, decider=interrupted)
    assert len(calls) == 1
    assert client.posts == []


def test_successful_plan_receipt_survives_catalog_presentation_change(tmp_path):
    client = PlanningClient()
    config = SimpleNamespace(codex_exec_output_dir=tmp_path)
    calls = []

    def decide(*args):
        calls.append(True)
        return CHOICE.copy()

    assert allocate_task_model(config, client, 'upgrade', 9, decider=decide) == CHOICE
    client.context['models'][0]['displayName'] = 'Renamed model'
    client.context['models'][0]['isDefault'] = True
    assert allocate_task_model(config, client, 'upgrade', 9, decider=decide) == CHOICE
    assert len(calls) == 1


def test_explicit_work_key_cannot_alias_earlier_identical_content(repo, roles):
    first = delegate(repo, roles)['tasks'][0]
    second = delegate(repo, roles, title='另一项封面', description='另一组要求',
        work_key='second-delivery-key', request_key='second-delivery-request')['tasks'][0]
    with pytest.raises(ValueError, match='revise'):
        previous_work(repo.connection, roles['project']['id'], roles['task']['conversation_id'],
            'second-delivery-key', contract_hash(first['title'], first['description'], []),
            roles['agents']['visual_production']['id'], 'visual_production')
    assert first['id'] != second['id']
    assert repo.connection.execute('SELECT COUNT(*) FROM hub_work_assignments').fetchone()[0] == 2


def test_handoff_context_retains_latest_correction_and_marks_excerpt(repo, lease_task):
    from codex_hub.execution_leases import ExecutionStore
    d = lease_task
    correction = '\n最新用户修改：必须保留原图四周白边，禁止重新生成主体。'
    description = '原始交付：制作封面。' + '中间资料。' * 900 + correction
    with repo.connection:
        repo.connection.execute('UPDATE tasks SET description=? WHERE id=?', (description, d['task']['id']))
    run = start(ExecutionStore(repo), d)
    handoff = ask(repo, d, run)
    context = handoff_context(repo.connection, repo.get_task(handoff['controller_task_id']))
    brief = context['original_brief']
    assert '原始交付' in brief['description']
    assert correction in brief['description']
    assert brief['description_excerpted'] is True
    assert len(brief['description']) <= 3000


def test_delivery_summary_retains_result_limitations_and_marks_excerpt(repo, lease_task):
    from codex_hub.execution_leases import ExecutionStore
    d = lease_task
    store = ExecutionStore(repo)
    run = start(store, d)
    caveat = '\n尚未完成：人物五官仍失真，禁止作为验收通过。'
    body = '已交付封面初稿。' + '过程说明。' * 500 + caveat
    store.complete(d['task']['id'], d['device']['id'], run['generation'], run['run_key'],
        **{**RESULT, 'body': body})
    event = completion_followups.summary_events(repo.connection, summaries(repo)[0]['id'])[0]
    assert '已交付封面初稿' in event['result']
    assert caveat in event['result']
    assert event['result_excerpted'] is True
    assert len(event['result']) <= 1200


@pytest.mark.parametrize('reason', [
    '因为专业人员忙，暂时由救火队员代做封面',
    '锦衣卫当前离线，因此救火队员代查最近案例',
    '工程师缺少配置，所以把系统接入交给救火队员',
    '视觉制作师额度不足，改派救火队员完成修图',
])
def test_explicit_specialist_unavailability_is_not_a_support_capability_gap(repo, roles, reason):
    before = len(repo.list_tasks(roles['project']['id']))
    with pytest.raises(ValueError, match='职责空缺'):
        delegate(repo, roles, work_type='general_support', fallback_reason=reason)
    assert len(repo.list_tasks(roles['project']['id'])) == before


def test_true_support_gap_may_explicitly_exclude_availability_as_its_reason(repo, roles):
    result = delegate(repo, roles, work_type='general_support',
        fallback_reason='这是独立资料翻译，现有专业职责均不适用；不是因为专业人员忙或离线')
    assert result['tasks'][0]['assigned_agent_id'] == roles['agents']['general_support']['id']


def test_corrupt_model_planning_receipt_does_not_trigger_new_paid_call(tmp_path):
    client = PlanningClient()
    config = SimpleNamespace(codex_exec_output_dir=tmp_path)
    calls = []

    def decide(*args):
        calls.append(True)
        return CHOICE.copy()

    allocate_task_model(config, client, 'upgrade', 9, decider=decide)
    receipt = next(tmp_path.rglob('task-9.json'))
    receipt.write_text('{incomplete', encoding='utf-8')
    with pytest.raises(AgentDecisionError, match='无法核验'):
        allocate_task_model(config, client, 'upgrade', 9, decider=decide)
    assert len(calls) == 1


@pytest.mark.parametrize('models', [[], [
    {'model': 'hub-service/1', 'supportedReasoningEfforts': [{'reasoningEffort': 'none'}]}
]])
def test_no_cli_catalog_never_launches_an_unverified_default(tmp_path, models):
    from codex_bridge.model_allocator import decide_model
    cli = tmp_path / 'codex.exe'
    cli.touch()

    class Process:
        @staticmethod
        def run(*args, **kwargs):
            raise AssertionError('no reported CLI planner may be launched')

    with pytest.raises(AgentDecisionError, match='没有上报'):
        decide_model(SimpleNamespace(codex_cli_path=cli, backend_options={}), {'models': models}, Process)


def test_new_catalog_model_is_explicitly_selected_without_inventing_familiar_id(tmp_path):
    from pathlib import Path
    from codex_bridge.model_allocator import decide_model
    cli = tmp_path / 'codex.exe'
    cli.touch()
    models = [{'model': 'synthetic-reported-cli', 'isDefault': True,
               'defaultReasoningEffort': 'low', 'supportedReasoningEfforts': [{'reasoningEffort': 'low'}]}]
    choice = {'model': models[0]['model'], 'reasoning_effort': 'low', 'reason': '设备目录明确支持'}

    class Process:
        @staticmethod
        def run(command, **kwargs):
            assert command[command.index('--model') + 1] == models[0]['model']
            assert 'model_reasoning_effort="low"' in command
            Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(choice), encoding='utf-8')
            return SimpleNamespace(returncode=0)

    assert decide_model(SimpleNamespace(codex_cli_path=cli, backend_options={}), {'models': models}, Process) == choice


def test_quota_fallback_never_reassigns_specialist_or_blocks_independent_work(hub):
    d = hub
    tid = capacity_task(d)
    original = d['repo'].get_task(tid)
    _, standby = reserve(d)
    reject(d, tid, capacity_run(d, tid))
    assert d['task']['id'] in visible(d)
    generation = capacity_run(d, tid)
    from codex_hub.model_policy import task_choice
    selected = task_choice(d['repo'].connection, tid)
    current = d['repo'].get_task(tid)
    assert selected['model'] == standby and selected['source'] == 'quota_fallback'
    assert (current['assigned_agent_id'], current['assigned_device_id'], current['conversation_id']) == (
        original['assigned_agent_id'], original['assigned_device_id'], original['conversation_id'])
    assert generation[0] == 2


@pytest.mark.parametrize('selection_source', ['model_request', 'model_selection'])
def test_project_delegation_rejects_api_model_before_creating_work(repo, roles, settings, selection_source):
    from codex_hub.device_capabilities import save_device_capabilities
    from codex_hub.model_services import ModelServices
    d = roles
    save_device_capabilities(settings.data_dir, d['device']['id'], {'model_services': True})
    sid = ModelServices(repo.connection, settings.data_dir).save(d['project']['id'], {
        'name': 'Synthetic standby', 'kind': 'ollama', 'base_url': 'http://127.0.0.1:11434/v1',
        'model': 'synthetic-tools', 'supports_tools': True, 'device_id': d['device']['id']})
    choice = {'model': f'hub-service/{sid}', 'reasoning_effort': 'none', 'reason': '测试错误路线'}
    before = len(repo.list_tasks(d['project']['id']))
    with pytest.raises(ValueError, match='Codex CLI'):
        delegate(repo, d, work_type='engineering', model_data_dir=settings.data_dir,
                 **{selection_source: choice})
    assert len(repo.list_tasks(d['project']['id'])) == before
    assert repo.connection.execute('SELECT COUNT(*) FROM hub_work_assignments').fetchone()[0] == 0


def test_controller_model_policy_write_contradicts_no_work_quota_proof(hub):
    from codex_hub.model_policy import save_policy
    d = hub
    tid = capacity_task(d)
    generation = capacity_run(d, tid)
    save_policy(d['repo'].connection, d['worker'], d['data_dir'], mode='controller',
                actor=f'controller-task:{tid}')
    result = reject(d, tid, generation)
    assert result['execution']['state'] == 'completed'
    assert result['task']['status'] == 'blocked'
    assert not d['repo'].connection.execute('SELECT 1 FROM hub_controller_cooldowns').fetchone()


def test_real_handoff_answer_contradicts_no_work_quota_proof(hub):
    from codex_hub.handoffs import answer_handoff
    d = hub
    worker_run = start(d['store'], d)
    question = ask(d['repo'], d, worker_run)
    reply_id = question['controller_task_id']
    generation = capacity_run(d, reply_id)
    reply = d['repo'].get_task(reply_id)
    answer_handoff(d['repo'], reply, d['device_id'], {
        'execution': {'generation': generation[0], 'run_key': generation[1]},
        'handoff_id': question['id'], 'answer': '保留原标题，按 16:9 制作。'})
    result = reject(d, reply_id, generation)
    assert result['execution']['state'] == 'completed'
    assert result['task']['status'] == 'blocked'
    assert not d['repo'].connection.execute('SELECT 1 FROM hub_controller_cooldowns').fetchone()


def test_definite_planner_preflight_failure_can_recover_without_paid_replay(tmp_path):
    from pathlib import Path
    from codex_bridge.model_allocator import decide_model
    client = PlanningClient()
    config = SimpleNamespace(codex_exec_output_dir=tmp_path, codex_cli_path=None, backend_options={})
    calls = []

    class Process:
        @staticmethod
        def run(command, **kwargs):
            calls.append(True)
            Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(CHOICE), encoding='utf-8')
            return SimpleNamespace(returncode=0)

    def decide(config, context):
        return decide_model(config, context, Process)

    with pytest.raises(AgentDecisionError, match='尚未就绪'):
        allocate_task_model(config, client, 'upgrade', 9, decider=decide)
    assert calls == []
    config.codex_cli_path = tmp_path / 'codex.exe'
    config.codex_cli_path.touch()
    assert allocate_task_model(config, client, 'upgrade', 9, decider=decide) == CHOICE
    assert len(calls) == 1
