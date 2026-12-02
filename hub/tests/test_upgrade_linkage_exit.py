"""Exit evidence is independent of CLI protocol success; never invokes a model."""
import io
import json
import subprocess
import threading
from pathlib import Path

import pytest

from codex_bridge.agent_runtime import read_execution_completion
from codex_bridge.codex_exec import CodexExecResult, CodexExecRunner
from codex_bridge.project_sessions import ProjectSessionRecoveryRequired, ProjectSessionStore
from test_project_exec import configuration, context


THREAD = '01a18355-7a8c-74e0-a3a1-f599a91f94d3'


@pytest.mark.parametrize('proof,code,ok,accepted', [
    (True, None, False, True), (False, 0, True, False), (False, 1, False, False),
    (False, None, False, False), (None, 0, True, True), (None, 1, False, True),
    (None, None, False, False), (True, None, True, False), (True, 1, True, False),
    (True, True, False, False), (1, 0, True, False), ('true', 1, False, False),
])
def test_disk_receipt_honors_explicit_exit_evidence(tmp_path, proof, code, ok, accepted):
    ctx = context(tmp_path)
    receipt = {key: ctx[key] for key in ('generation', 'run_key')}
    receipt.update(execution_stopped=proof, returncode=code, ok=ok, last_message='', error='')
    path = Path(ctx['receipt_path'])
    path.write_text(json.dumps(receipt), encoding='utf-8')
    assert (read_execution_completion(path, ctx) is not None) == accepted


def test_confirmed_prelaunch_failure_persists_proof_without_exit_code(tmp_path):
    config = configuration(tmp_path)
    config.codex_cli_path = None
    ctx = context(tmp_path); ctx['execution_route'] = 'direct'
    result = CodexExecRunner(config).run('project-one', config.projects['project-one'], tmp_path/'p.md',
                                        'fixture', execution_context=ctx)
    assert not result.ok and result.execution_stopped is True and result.returncode is None
    assert read_execution_completion(Path(ctx['receipt_path']), ctx)['execution_stopped'] is True


def test_process_constructor_failure_records_proof_and_aborts_pending_session(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    def fail(*_a, **_kw):
        raise OSError('synthetic Popen failure')
    monkeypatch.setattr(subprocess, 'Popen', fail)
    ctx = context(tmp_path)
    result = CodexExecRunner(config).run('project-one', config.projects['project-one'], tmp_path/'p.md',
                                        'fixture', execution_context=ctx)
    assert not result.ok and result.execution_stopped is True and result.returncode is None
    assert read_execution_completion(Path(ctx['receipt_path']), ctx) is not None
    binding = next((tmp_path/'project-sessions/bindings').glob('*.json'))
    assert json.loads(binding.read_text())['pending_run'] is None


@pytest.mark.parametrize('proof', [None, False, True])
def test_timeout_exception_only_carries_explicit_stop_evidence(tmp_path, proof):
    config = configuration(tmp_path)
    class Timeout:
        def run(self, command, **_kwargs):
            error = subprocess.TimeoutExpired(command, 30, output='partial output')
            if proof is not None:
                error.hub_execution_stopped = proof
            raise error
    ctx = context(tmp_path); ctx['execution_route'] = 'direct'
    result = CodexExecRunner(config, Timeout()).run('project-one', config.projects['project-one'],
                tmp_path/'p.md', 'fixture', execution_context=ctx)
    assert not result.ok and result.returncode is None
    assert result.execution_stopped is (proof is True)
    assert (read_execution_completion(Path(ctx['receipt_path']), ctx) is not None) == (proof is True)


@pytest.mark.parametrize('proof', [None, False, True])
def test_normal_returncode_does_not_override_unknown_tree_at_wrapper(tmp_path, proof):
    config = configuration(tmp_path)
    class Completed:
        def run(self, command, **_kwargs):
            result = subprocess.CompletedProcess(command, 0, '', '')
            result.hub_execution_stopped = proof
            return result
    ctx = context(tmp_path); ctx['execution_route'] = 'direct'
    result = CodexExecRunner(config, Completed()).run('project-one', config.projects['project-one'],
                tmp_path/'p.md', 'fixture', execution_context=ctx)
    assert result.execution_stopped is proof
    assert result.ok is (proof is not False)
    assert (read_execution_completion(Path(ctx['receipt_path']), ctx) is not None) == (proof is not False)


def test_unclassified_io_failure_is_not_claimed_to_be_unstarted(tmp_path):
    config = configuration(tmp_path)
    class Broken:
        def run(self, command, **_kwargs):
            raise OSError('post-launch transport failed')
    ctx = context(tmp_path); ctx['execution_route'] = 'direct'
    result = CodexExecRunner(config, Broken()).run('project-one', config.projects['project-one'],
                tmp_path/'p.md', 'fixture', execution_context=ctx)
    assert result.execution_stopped is False
    assert 'could not start' not in result.error
    assert read_execution_completion(Path(ctx['receipt_path']), ctx) is None


class CancelAfterLaunch:
    def __init__(self):
        self.calls = 0

    def is_set(self):
        self.calls += 1
        return self.calls > 1


class SimulatedProcess:
    def __init__(self):
        self.stdin = io.StringIO()
        self.stdout = io.StringIO('partial output\n')
        self.stderr = io.StringIO('')
        self.returncode = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def poll(self):
        return self.returncode

    def wait(self, **_kwargs):
        assert self.returncode is not None
        return self.returncode

    def communicate(self, **_kwargs):
        assert self.returncode is not None
        return 'partial output\n', ''


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('stop_confirmed', [False, True])
@pytest.mark.parametrize('cancel', [False, True])
def test_cancel_and_timeout_preserve_child_tree_evidence(tmp_path, monkeypatch, streaming, stop_confirmed, cancel):
    process = SimulatedProcess()
    monkeypatch.setattr(subprocess, 'Popen', lambda *_a, **_kw: process)
    runner = CodexExecRunner(configuration(tmp_path))
    def stop(owned):
        assert owned is process
        owned.returncode = -9  # Parent exits even if descendant proof fails.
        return stop_confirmed
    monkeypatch.setattr(runner, '_stop_owned_process_tree', stop)
    kwargs = {'progress_callback': lambda *_: None} if streaming else {}
    event = CancelAfterLaunch() if cancel else threading.Event()
    if cancel:
        result = runner._run_cancellable(['fixture'], '', 30, {}, event, **kwargs)
        assert result.returncode == -9 and result.hub_protocol_complete is False
        assert result.hub_execution_stopped is stop_confirmed
    else:
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            runner._run_cancellable(['fixture'], '', -1, {}, event, **kwargs)
        assert raised.value.hub_execution_stopped is stop_confirmed


def test_project_receipt_does_not_clear_pending_when_parent_exited_but_tree_unknown(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    runner = CodexExecRunner(config)
    def unconfirmed(*_a, project_session, **_kw):
        project_session.start()
        return CodexExecResult(ok=False, command=[], returncode=1,
            stdout=json.dumps({'type': 'thread.started', 'thread_id': THREAD})+'\n'+json.dumps({'type': 'turn.failed'}),
            stderr='', last_message='partial', output_path=tmp_path/'answer.md', execution_stopped=False)
    monkeypatch.setattr(runner, '_run', unconfirmed)
    ctx = context(tmp_path)
    result = runner.run('project-one', config.projects['project-one'], tmp_path/'p.md', 'fixture', execution_context=ctx)
    assert result.execution_stopped is False and result.ok is False and result.returncode == 1
    assert read_execution_completion(Path(ctx['receipt_path']), ctx) is None
    store = ProjectSessionStore(tmp_path/'project-sessions')
    with pytest.raises(ProjectSessionRecoveryRequired):
        with store.acquire(device_id=8, project_slug='project-one', conversation_id=12, assigned_agent_id=2,
                           project_path=config.projects['project-one'], run_key='another', generation=2):
            pytest.fail('unknown child process must retain pending state')


def test_confirmed_timeout_can_be_failed_project_receipt_without_protocol_success(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    runner = CodexExecRunner(config)
    def timed_out(*_a, project_session, **_kw):
        project_session.start()
        return CodexExecResult(ok=False, command=[], returncode=None,
            stdout=json.dumps({'type': 'thread.started', 'thread_id': THREAD}), stderr='',
            last_message='unfinished', output_path=tmp_path/'answer.md', error='timeout', execution_stopped=True)
    monkeypatch.setattr(runner, '_run', timed_out)
    ctx = context(tmp_path)
    result = runner.run('project-one', config.projects['project-one'], tmp_path/'p.md', 'fixture', execution_context=ctx)
    assert result.execution_stopped is True and not result.ok and not result.protocol_complete
    assert read_execution_completion(Path(ctx['receipt_path']), ctx)['ok'] is False
    # Recovery preserves a failed receipt, not a fabricated success or new invocation.
    monkeypatch.setattr(runner, '_run', lambda *_a, **_kw: pytest.fail('must recover existing failure receipt'))
    replay = runner.run('project-one', config.projects['project-one'], tmp_path/'p.md', 'fixture', execution_context=ctx)
    assert not replay.ok and replay.execution_stopped is True and replay.returncode is None


def test_protocol_rejection_preserves_exit_proof_but_cannot_report_success(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    runner = CodexExecRunner(config)
    def invalid_protocol(*_a, project_session, **_kw):
        project_session.start()
        return CodexExecResult(ok=True, command=[], returncode=0, stdout='', stderr='', last_message='unverified',
                               output_path=tmp_path/'answer.md', execution_stopped=True)
    monkeypatch.setattr(runner, '_run', invalid_protocol)
    ctx = context(tmp_path)
    result = runner.run('project-one', config.projects['project-one'], tmp_path/'p.md', 'fixture', execution_context=ctx)
    assert result.execution_stopped is True and not result.ok and result.returncode == 0
    assert result.last_message == ''
    assert read_execution_completion(Path(ctx['receipt_path']), ctx)['ok'] is False
