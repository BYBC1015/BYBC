"""Offline fault injection for durable device/runtime linkage; no model calls."""
import json
from contextlib import closing
from pathlib import Path

import pytest

from codex_bridge.agent_runtime import read_execution_completion
from codex_bridge.project_sessions import ProjectSessionMismatch, ProjectSessionStore
from codex_hub.db import connect_database
from codex_hub.device_capabilities import load_device_capabilities, save_device_capabilities
from codex_hub.execution_leases import ExecutionConflict, ExecutionStore, latest_execution
from codex_hub.repository import Repository
from test_execution_leases import RESULT, lease_task, start
from test_agents import token_headers


def disconnected(repo, data):
    clock = [1000.0]
    store = ExecutionStore(repo, clock=lambda: clock[0], lease_seconds=30)
    execution = start(store, data)
    clock[0] += 31
    state = store.reconcile(data['task']['id'], data['device']['id'])
    assert state['execution']['state'] == 'uncertain'
    return store, clock, execution


def test_same_live_execution_renews_after_disconnect_and_server_restart(repo, lease_task):
    data = lease_task
    store, clock, execution = disconnected(repo, data)
    task_id, device_id = data['task']['id'], data['device']['id']
    database = repo.connection.execute('PRAGMA database_list').fetchone()['file']
    with closing(connect_database(Path(database))) as connection:
        restarted = ExecutionStore(Repository(connection), clock=lambda: clock[0], lease_seconds=30)
        recovered = restarted.renew(task_id, device_id, execution['generation'], execution['run_key'])
        assert recovered['execution']['state'] == 'running'
        assert recovered['task']['status'] == 'in_progress'
        assert recovered['execution']['generation'] == execution['generation']
        assert recovered['execution']['task_version'] == recovered['task']['status_version']
        assert recovered['execution']['lease_until'] == clock[0] + 30
        # Reconnecting never grants a second start or a new generation.
        with pytest.raises(ExecutionConflict):
            restarted.start(task_id, device_id, execution['generation'], execution['run_key'])
        with pytest.raises(ExecutionConflict):
            restarted.acquire(task_id, device_id, 'not-an-authorized-replay')
        accepted = restarted.complete(task_id, device_id, execution['generation'], execution['run_key'], **RESULT)
        replay = restarted.complete(task_id, device_id, execution['generation'], execution['run_key'], **RESULT)
        assert accepted['accepted'] and replay['replayed']
    assert repo.connection.execute('SELECT COUNT(*) FROM hub_task_executions').fetchone()[0] == 1
    assert repo.connection.execute('SELECT COUNT(*) FROM entries WHERE task_id=?', (task_id,)).fetchone()[0] == 1


def test_authenticated_renew_endpoint_recovers_original_execution(client, repo, lease_task):
    data = lease_task
    _, _, execution = disconnected(repo, data)
    path = f"/api/projects/lease-testing/tasks/{data['task']['id']}/execution/renew"
    assert client.post(path, json=execution).status_code == 401
    headers = token_headers(repo, data['device'])
    assert client.post(path, headers=headers, json={**execution, 'run_key': 'wrong-generation-proof'}).status_code == 409
    restored = client.post(path, headers=headers, json=execution)
    assert restored.status_code == 200
    assert restored.json()['execution']['state'] == 'running'
    assert restored.json()['execution']['generation'] == execution['generation']


@pytest.mark.parametrize('status', ['cancelled', 'done', 'open'])
def test_disconnect_recovery_never_overrides_newer_human_status(repo, lease_task, status):
    data = lease_task
    store, _, execution = disconnected(repo, data)
    task_id, device_id = data['task']['id'], data['device']['id']
    repo.update_task_status(task_id, status, 'Explicit human decision')
    with pytest.raises(ExecutionConflict):
        store.renew(task_id, device_id, execution['generation'], execution['run_key'])
    with pytest.raises(ExecutionConflict):
        store.complete(task_id, device_id, execution['generation'], execution['run_key'], **RESULT)
    assert repo.get_task(task_id)['status'] == status


def test_device_rebinding_keeps_old_execution_fenced_and_agent_identity_durable(repo, lease_task):
    data = lease_task
    store, _, execution = disconnected(repo, data)
    other = repo.create_device(label='BYBC-PRO isolated fixture')
    repo.add_project_member(data['project']['id'], other['id'], 'write')
    agent = data['worker']
    data['agents'].update(data['project']['id'], agent['id'], job=agent['job'], instructions='',
                          device_id=other['id'], active=True)
    task_id, original = data['task']['id'], data['device']['id']
    assert repo.get_task(task_id)['assigned_device_id'] == original
    assert data['agents'].get(data['project']['id'], agent['id'])['device_id'] == other['id']
    with pytest.raises(ExecutionConflict):
        store.renew(task_id, other['id'], execution['generation'], execution['run_key'])
    with pytest.raises(ExecutionConflict):
        store.acquire(task_id, other['id'], 'foreign-device-reconnect')
    renewed = store.renew(task_id, original, execution['generation'], execution['run_key'])
    assert renewed['execution']['device_id'] == original
    assert store.complete(task_id, original, execution['generation'], execution['run_key'], **RESULT)['accepted']
    fresh = repo.create_task(data['project']['id'], 'Next explicit task', assigned_agent_id=agent['id'])
    assert fresh['assigned_device_id'] == other['id']
    assert fresh['assigned_agent_id'] == agent['id']


def test_recovery_keeps_human_blocker_even_when_status_version_did_not_change(repo, lease_task):
    store, _, execution = disconnected(repo, lease_task)
    task_id, device_id = lease_task['task']['id'], lease_task['device']['id']
    repo.update_task_status(task_id, 'blocked', 'Human says do not continue; inspect inputs first')
    with pytest.raises(ExecutionConflict):
        store.renew(task_id, device_id, execution['generation'], execution['run_key'])
    with pytest.raises(ExecutionConflict):
        store.complete(task_id, device_id, execution['generation'], execution['run_key'], **RESULT)
    assert repo.get_task(task_id)['status'] == 'blocked'


def test_uncertain_and_cancelled_executions_hold_resources_until_exit_proof(repo, lease_task):
    data = lease_task
    store, _, execution = disconnected(repo, data)
    task_id, device_id = data['task']['id'], data['device']['id']
    other = repo.create_task(data['project']['id'], 'Shared resource contender', assigned_agent_id=data['worker']['id'])
    with pytest.raises(ExecutionConflict, match='共享工程'):
        store.acquire(other['id'], device_id, 'resource-contender-stable')
    repo.update_task_status(task_id, 'cancelled')
    with pytest.raises(ExecutionConflict, match='共享工程'):
        store.acquire(other['id'], device_id, 'resource-contender-stable')
    store.acknowledge_stopped(task_id, device_id, execution['generation'], execution['run_key'])
    assert store.acquire(other['id'], device_id, 'resource-contender-stable')['execution']['state'] == 'prepared'


def test_confirmed_stopped_execution_requires_later_explicit_reopen(repo, lease_task):
    data = lease_task
    store = ExecutionStore(repo)
    execution = start(store, data)
    task_id, device_id = data['task']['id'], data['device']['id']
    cancelled = repo.update_task_status(task_id, 'cancelled', 'User cancellation')
    stopped = store.acknowledge_stopped(task_id, device_id, execution['generation'], execution['run_key'])
    assert stopped['execution']['state'] == 'stopped'
    assert stopped['execution']['task_version'] == cancelled['status_version']
    with pytest.raises(ExecutionConflict):
        store.acquire(task_id, device_id, 'new-explicit-reopened-run')
    reopened = repo.update_task_status(task_id, 'open', 'User explicitly reopens')
    # A retry of the old stop acknowledgement must not consume the new version.
    assert store.acknowledge_stopped(task_id, device_id, execution['generation'], execution['run_key'])['execution'] == stopped['execution']
    following = store.acquire(task_id, device_id, 'new-explicit-reopened-run')['execution']
    assert following['generation'] == execution['generation'] + 1
    assert following['task_version'] == reopened['status_version']
    assert store.acquire(task_id, device_id, following['run_key'])['execution'] == following
    for operation in (store.renew, store.start, store.acknowledge_stopped):
        with pytest.raises(ExecutionConflict):
            operation(task_id, device_id, execution['generation'], execution['run_key'])
    with pytest.raises(ExecutionConflict):
        store.complete(task_id, device_id, execution['generation'], execution['run_key'], **RESULT)
    assert latest_execution(repo.connection, task_id)['state'] == 'prepared'


@pytest.mark.parametrize('state', ['running', 'uncertain'])
def test_reopening_never_releases_unconfirmed_old_process(repo, lease_task, state):
    data = lease_task
    if state == 'uncertain':
        store, _, execution = disconnected(repo, data)
    else:
        store = ExecutionStore(repo)
        execution = start(store, data)
    task_id, device_id = data['task']['id'], data['device']['id']
    repo.update_task_status(task_id, 'cancelled')
    repo.update_task_status(task_id, 'open')
    with pytest.raises(ExecutionConflict):
        store.acquire(task_id, device_id, 'unsafe-explicit-reopen-run')
    with pytest.raises(ExecutionConflict):
        store.acknowledge_stopped(task_id, device_id, execution['generation'], execution['run_key'])
    assert latest_execution(repo.connection, task_id)['state'] == state


@pytest.mark.parametrize('status,advance', [('open', False), ('claimed', True)])
def test_stopped_generation_cannot_restart_without_new_open_version(repo, lease_task, status, advance):
    data = lease_task
    store = ExecutionStore(repo)
    execution = start(store, data)
    task_id, device_id = data['task']['id'], data['device']['id']
    repo.update_task_status(task_id, 'cancelled')
    store.acknowledge_stopped(task_id, device_id, execution['generation'], execution['run_key'])
    repo.connection.execute('UPDATE tasks SET status=?,status_version=status_version+? WHERE id=?',
                            (status, int(advance), task_id))
    repo.connection.commit()
    with pytest.raises(ExecutionConflict):
        store.acquire(task_id, device_id, 'cannot-bypass-explicit-open')


@pytest.mark.parametrize('invalid', [None, True, False, '0', 0.0, [], {}])
def test_unknown_or_malformed_exit_code_is_not_stop_proof(tmp_path, invalid):
    execution = {'generation': 1, 'run_key': 'stable-completion-key'}
    path = tmp_path / 'completion.json'
    path.write_text(json.dumps({**execution, 'ok': False, 'returncode': invalid,
                                'last_message': 'partial', 'error': 'exit unknown'}), encoding='utf-8')
    original = path.read_bytes()
    assert read_execution_completion(path, execution) is None
    assert path.read_bytes() == original


@pytest.mark.parametrize('changes', [{'generation': True}, {'generation': 1.0}, {'ok': True, 'returncode': 9}])
def test_receipt_requires_exact_generation_and_consistent_success(tmp_path, changes):
    execution = {'generation': 1, 'run_key': 'stable-completion-key'}
    path = tmp_path / 'completion.json'
    payload = {**execution, 'ok': True, 'returncode': 0, 'last_message': 'result', 'error': '', **changes}
    path.write_text(json.dumps(payload), encoding='utf-8')
    assert read_execution_completion(path, execution) is None


@pytest.mark.parametrize('ok,returncode', [(True, 0), (False, 1), (False, -15), (False, 0)])
def test_confirmed_exit_receipts_remain_recoverable(tmp_path, ok, returncode):
    execution = {'generation': 1, 'run_key': 'stable-completion-key'}
    path = tmp_path / 'completion.json'
    payload = {**execution, 'ok': ok, 'returncode': returncode, 'last_message': 'result', 'error': ''}
    path.write_text(json.dumps(payload), encoding='utf-8')
    assert read_execution_completion(path, execution) == payload


@pytest.mark.parametrize('corrupt', ['null', '[]', '"unexpected"', '42'])
def test_invalid_capability_document_does_not_hide_other_device(tmp_path, corrupt):
    saved = save_device_capabilities(tmp_path, 2, {'execution_backend': 'codex', 'machine_name': 'BYBC-PRO'})
    path = tmp_path / 'device-capabilities' / '1.json'
    path.write_text(corrupt, encoding='utf-8')
    values = load_device_capabilities(tmp_path, [1, 2])
    assert 1 not in values
    assert values[2] == saved
    assert path.read_text(encoding='utf-8') == corrupt


def test_model_capabilities_stay_scoped_to_execution_device(tmp_path):
    from codex_hub.model_policy import available_models, validate_choice
    for device_id, machine, model in [(1, 'BYBC-YOLO', 'gpt-6.2-sol'), (2, 'BYBC-PRO', 'gpt-6.2-astra')]:
        save_device_capabilities(tmp_path, device_id, {'execution_backend': 'codex', 'machine_name': machine,
            'codex': {'models': [{'model': model, 'displayName': model,
                                 'supportedReasoningEfforts': [{'reasoningEffort': 'high'}],
                                 'defaultReasoningEffort': 'high'}]}})
    yolo, pro = available_models(tmp_path, 1), available_models(tmp_path, 2)
    assert [item['model'] for item in yolo] == ['gpt-6.2-sol']
    assert [item['model'] for item in pro] == ['gpt-6.2-astra']
    with pytest.raises(ValueError, match='尚未上报'):
        validate_choice({'model': 'gpt-6.2-sol', 'reasoning_effort': 'high'}, pro)


def test_same_agent_different_device_and_workspace_cannot_adopt_foreign_cli_thread(tmp_path):
    store = ProjectSessionStore(tmp_path / 'sessions')
    first_workspace, second_workspace = tmp_path / 'yolo', tmp_path / 'pro'
    first_workspace.mkdir(); second_workspace.mkdir()
    scope = dict(device_id='BYBC-YOLO', project_slug='sample', conversation_id=7,
                 assigned_agent_id=3, project_path=first_workspace, run_key='first', generation=1)
    with store.acquire(**scope) as lease:
        lease.start()
        lease.observe_jsonl('{"type":"thread.started","thread_id":"01a18355-7a8c-74e0-a3a1-f599a91f94d3"}\n'
                            '{"type":"turn.completed"}')
        lease.complete(ok=True, returncode=0, last_message='saved')
    with pytest.raises(ProjectSessionMismatch):
        with store.acquire(**{**scope, 'project_path': second_workspace}):
            pytest.fail('same identity must not silently change cwd')
    with store.acquire(**{**scope, 'device_id': 'BYBC-PRO', 'project_path': second_workspace}) as lease:
        assert lease.session_id is None
        assert lease.cached_receipt is None
