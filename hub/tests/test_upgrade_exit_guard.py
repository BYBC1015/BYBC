import json
from pathlib import Path

import pytest

from codex_bridge.codex_exec import CodexExecResult
from test_execution_recovery import runtime, restart, isolated_model_allocator  # noqa: F401


class UncertainExecutor:
    def __init__(self, stopped=None, returncode=None):
        self.calls = 0
        self.stopped = stopped
        self.returncode = returncode

    def run(self, *args, execution_context=None, **kwargs):
        self.calls += 1
        result = CodexExecResult(ok=False, command=[], returncode=self.returncode,
            stdout='', stderr='', last_message='执行超时，子进程尚待核对',
            output_path=Path(execution_context['receipt_path']).with_suffix('.txt'), error='timeout')
        # A dynamic attribute also reproduces the bug against the baseline dataclass.
        result.execution_stopped = self.stopped
        return result


@pytest.mark.parametrize(('stopped', 'code'), [(None, None), (False, 1), (False, 0)])
def test_unknown_exit_never_completes_or_acknowledges_cancellation(repo, tmp_path, stopped, code):
    runner, client, _ = runtime(repo, tmp_path)
    runner.executor = executor = UncertainExecutor(stopped, code)
    runner.process_once()
    assert client.complete_calls == 0
    assert client.store.reconcile(client.task_id, client.device['id'])['execution']['state'] == 'running'
    receipt = runner.state.get_task_delivery('agent-test', client.task_id)
    assert receipt['stage'] == 'agent_exit_unconfirmed'
    assert receipt['result_summary']
    repo.update_task_status(client.task_id, 'cancelled')
    acknowledgements = []
    client.acknowledge_task_stopped = lambda *args: acknowledgements.append(args)
    restored = restart(runner, client, executor)
    restored.process_once()
    assert not acknowledgements
    assert executor.calls == 1


def test_confirmed_unstarted_failure_can_complete_without_exit_code(repo, tmp_path):
    runner, client, _ = runtime(repo, tmp_path)
    runner.executor = UncertainExecutor(True, None)
    runner.process_once()
    assert client.complete_calls == 1
    assert repo.get_task(client.task_id)['status'] == 'blocked'


def test_later_verified_completion_recovers_original_without_reexecuting(repo, tmp_path):
    runner, client, _ = runtime(repo, tmp_path)
    runner.executor = executor = UncertainExecutor()
    runner.process_once()
    assert client.complete_calls == 0
    receipt = runner.state.get_task_delivery('agent-test', client.task_id)
    Path(receipt['completion_path']).parent.mkdir(parents=True, exist_ok=True)
    Path(receipt['completion_path']).write_text(json.dumps({
        'generation': receipt['execution']['generation'], 'run_key': receipt['run_key'],
        'ok': False, 'returncode': 1, 'execution_stopped': True,
        'last_message': '已确认进程退出，保留实际错误。', 'error': 'tool failed',
        'output_path': receipt['output_path'],
    }), encoding='utf-8')
    restart(runner, client, executor).process_once()
    assert executor.calls == client.complete_calls == 1
    assert repo.get_task(client.task_id)['status'] == 'blocked'
