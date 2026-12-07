"""Cancellation diagnostics must survive a failed stop and bounded pipe drain."""
import json
import subprocess
import threading
import sys
import time
from types import SimpleNamespace

import pytest

from codex_bridge.codex_exec import CodexExecRunner
from codex_bridge.config import BridgeConfig
from codex_bridge.agent_runtime import read_execution_completion
from test_execution_recovery import runtime, restart, isolated_model_allocator  # noqa: F401
from test_project_exec import configuration, context


class BlockedDrainProcess:
    def __init__(self, event, *, drain_fails=True, returncode=1):
        self.event = event
        self.returncode = returncode
        self.drain_fails = drain_fails
        self.calls = []
        self.caller = threading.get_ident()
        self.exit_on_caller = False
        self.release = threading.Event()
        self.cleaned = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.exit_on_caller |= threading.get_ident() == self.caller
        self.cleaned.set()

    def poll(self):
        return self.returncode

    def communicate(self, input=None, timeout=None):
        self.calls.append((input, timeout))
        if timeout is None:
            assert self.release.wait(3), 'test did not release background drain'
            return 'late output', 'late stderr'
        if len(self.calls) == 1:
            self.event.set()
            raise subprocess.TimeoutExpired(['fixture'], timeout)
        if self.drain_fails:
            raise subprocess.TimeoutExpired(['fixture'], timeout,
                output='partial output'.encode(), stderr='partial stderr'.encode())
        return 'complete output', 'complete stderr'


@pytest.fixture
def cancellation_case(tmp_path, monkeypatch):
    processes = []
    def create(*, drain_fails=True, returncode=1, tree_stopped=False):
        event = threading.Event()
        process = BlockedDrainProcess(event, drain_fails=drain_fails, returncode=returncode)
        processes.append(process)
        monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: process)
        cli = tmp_path/'codex.cmd'
        cli.write_text('@echo off', encoding='utf-8')
        config = BridgeConfig(hub='https://fixture.invalid',token='fixture',
            prompt_dir=tmp_path/'prompts',state_path=tmp_path/'state.json', projects={},
            codex_cli_path=cli,codex_exec_output_dir=tmp_path/'outputs',codex_exec_timeout_seconds=60)
        runner = CodexExecRunner(config)
        stops = []
        def stop(owned):
            assert owned is process
            stops.append(owned)
            return tree_stopped
        monkeypatch.setattr(runner, '_stop_owned_process_tree', stop)
        result = runner._run('fixture',tmp_path,tmp_path/'prompt.md','input once',cancel_event=event)
        return result, process, stops
    yield create
    for process in processes:
        process.release.set()
        assert process.cleaned.wait(3)


@pytest.mark.parametrize('returncode',[None,0,1])
def test_cancel_cause_and_uncertain_exit_survive_drain_timeout(cancellation_case, returncode):
    result, process, stops = cancellation_case(returncode=returncode)
    assert not result.ok and result.execution_stopped is False
    assert 'Hub 已明确撤销' in result.error
    assert 'timed out after 60' not in result.error
    assert result.stdout == 'partial output'
    assert 'partial stderr' in result.stderr
    assert not result.protocol_complete
    assert len(stops) == 1
    assert not process.exit_on_caller, 'Popen.__exit__ may block on pipes/wait after drain timeout'
    assert [text for text, _ in process.calls if text is not None] == ['input once']
    diagnostic = json.loads(result.output_path.with_suffix('.diagnostic.json').read_text(encoding='utf-8'))
    assert 'Hub 已明确撤销' in diagnostic['error']


@pytest.mark.parametrize('tree_stopped',[False,True])
def test_successful_drain_keeps_cancellation_and_exit_proof(cancellation_case,tree_stopped):
    result, process, stops = cancellation_case(drain_fails=False,tree_stopped=tree_stopped)
    assert not result.ok and result.execution_stopped is tree_stopped
    assert 'Hub 已明确撤销' in result.error
    assert result.stdout == 'complete output'
    assert process.exit_on_caller and len(stops)==1


def test_drain_timeout_never_claims_exit_even_when_tree_stop_reported_success(cancellation_case):
    result, process, _ = cancellation_case(tree_stopped=True)
    assert result.execution_stopped is False
    assert 'Hub 已明确撤销' in result.error
    assert not process.exit_on_caller


def test_deadline_drain_timeout_stays_uncertain_and_does_not_wait_in_caller(monkeypatch):
    process=BlockedDrainProcess(threading.Event())
    process.calls.append((None,1))  # force the bounded drain to time out immediately
    monkeypatch.setattr(subprocess,'Popen',lambda *a,**k:process)
    runner=CodexExecRunner(SimpleNamespace())
    monkeypatch.setattr(runner,'_stop_owned_process_tree',lambda owned:False)
    try:
        with pytest.raises(subprocess.TimeoutExpired) as exc:
            runner._run_cancellable(['fixture'],'',0,{},threading.Event())
        assert getattr(exc.value,'hub_execution_stopped',None) is False
        assert exc.value.stdout=='partial output'
        assert not process.exit_on_caller
    finally:
        process.release.set()
        assert process.cleaned.wait(3)


def test_real_inherited_pipe_does_not_delay_cancel_result(monkeypatch, record_property):
    event=threading.Event()
    cleaned=threading.Event()
    original=subprocess.Popen
    class ShortDrainProcess(original):
        def __init__(self,*args,**kwargs):
            super().__init__(*args,**kwargs)
            event.set()
        def communicate(self,*args,timeout=None,**kwargs):
            return super().communicate(*args,timeout=min(timeout,.05) if timeout is not None else None,**kwargs)
        def __exit__(self,*args):
            try:
                return super().__exit__(*args)
            finally:
                cleaned.set()
    monkeypatch.setattr(subprocess,'Popen',ShortDrainProcess)
    runner=CodexExecRunner(SimpleNamespace())
    # No termination attempts at all: both isolated processes exit naturally.
    monkeypatch.setattr(runner,'_stop_owned_process_tree',lambda owned:False)
    code='import subprocess,sys;subprocess.Popen([sys.executable,"-c","import time;time.sleep(2)"]);print("partial",flush=True)'
    started=time.monotonic()
    result=None
    try:
        try:
            result=runner._run_cancellable([sys.executable,'-c',code],'',5,{},event)
        except subprocess.TimeoutExpired:
            pass
        elapsed=time.monotonic()-started
        record_property('cancel_return_seconds',elapsed)
        assert elapsed < 1.0, 'caller waited for inherited pipe after bounded drain timed out'
        assert result is not None and 'Hub 已明确撤销' in result.stderr
        assert result.hub_execution_stopped is False
    finally:
        assert cleaned.wait(5), 'isolated natural-exit processes were not reaped'


def test_cancel_drain_result_persists_uncertainty_in_completion_receipt(cancellation_case,tmp_path,monkeypatch):
    result,_,_=cancellation_case(returncode=1)
    config=configuration(tmp_path)
    ctx=context(tmp_path);ctx['execution_route']='direct'
    runner=CodexExecRunner(config)
    monkeypatch.setattr(runner,'_run',lambda *a,**k:result)
    runner.run('project-one',config.projects['project-one'],tmp_path/'p.md','fixture',execution_context=ctx)
    from pathlib import Path
    path=Path(ctx['receipt_path'])
    receipt=json.loads(path.read_text(encoding='utf-8'))
    assert receipt['execution_stopped'] is False
    assert 'Hub 已明确撤销' in receipt['error']
    assert read_execution_completion(path,ctx) is None


def test_cancel_drain_result_never_replays_or_releases_execution(cancellation_case,repo,tmp_path):
    result,_,_=cancellation_case(returncode=1)
    runner,client,_=runtime(repo,tmp_path)
    class Executor:
        calls=0
        def run(self,*args,**kwargs):
            self.calls+=1
            return result
    executor=Executor();runner.executor=executor
    runner.process_once()
    record=runner.state.get_task_delivery('agent-test',client.task_id)
    assert record['stage']=='agent_exit_unconfirmed'
    assert client.complete_calls==0 and executor.calls==1
    assert client.store.reconcile(client.task_id,client.device['id'])['execution']['state']=='running'
    restored=restart(runner,client,executor)
    restored.process_once()
    repo.update_task_status(client.task_id,'cancelled')
    acknowledgements=[]
    client.acknowledge_task_stopped=lambda *args:acknowledgements.append(args)
    restart(restored,client,executor).process_once()
    assert client.complete_calls==0 and executor.calls==1 and not acknowledgements
    execution=repo.connection.execute('SELECT state FROM hub_task_executions WHERE task_id=?',(client.task_id,)).fetchone()
    assert execution['state'] in ('running','uncertain')
