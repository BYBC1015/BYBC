import json
import pytest
from codex_bridge.runner import ProcessResult

from test_execution_recovery import runtime, restart, isolated_model_allocator  # noqa: F401


def test_completed_task_explicitly_reopened_runs_one_new_generation(repo,tmp_path):
    runner,client,executor=runtime(repo,tmp_path)
    runner.process_once()
    assert len(executor.calls)==1
    old=client.store.reconcile(client.task_id,client.device['id'])['execution']
    repo.update_task_status(client.task_id,'open','用户明确要求继续修改')
    runner.process_once();runner.process_once()
    current=client.store.reconcile(client.task_id,client.device['id'])['execution']
    assert len(executor.calls)==2 and current['generation']==old['generation']+1
    assert current['state']=='completed'


def test_confirmed_stopped_task_reopens_and_archives_rejected_receipt(repo,tmp_path):
    runner,client,executor=runtime(repo,tmp_path)
    client.fail_start_ack=True
    runner.process_once()
    receipt=runner.state.get_task_delivery('agent-test',client.task_id)
    old=client.store.reconcile(client.task_id,client.device['id'])['execution']
    assert not executor.calls
    repo.update_task_status(client.task_id,'cancelled')
    # In this fixture no local process started after the lost start acknowledgement.
    client.store.acknowledge_stopped(client.task_id,client.device['id'],old['generation'],old['run_key'])
    runner.process_once()
    assert runner.state.get_task_delivery('agent-test',client.task_id)['stage']=='agent_result_rejected'
    repo.update_task_status(client.task_id,'open','用户明确重新安排')
    client.fail_start_ack=False
    restored=restart(runner,client,executor)
    restored.process_once();restored.process_once()
    current=client.store.reconcile(client.task_id,client.device['id'])['execution']
    assert len(executor.calls)==1 and current['generation']==old['generation']+1
    archives=list(runner.config.state_path.with_suffix('.agent-history').glob('*.json'))
    assert len(archives)==1
    saved=json.loads(archives[0].read_text(encoding='utf-8'))
    assert saved['receipt']['run_key']==receipt['run_key']


@pytest.mark.parametrize('failure',['unconfirmed','network','stale_inbox'])
def test_reopen_requires_confirmed_exit_and_matching_fresh_task_version(repo,tmp_path,failure):
    runner,client,executor=runtime(repo,tmp_path)
    client.fail_start_ack=True
    runner.process_once()
    repo.update_task_status(client.task_id,'cancelled')
    old=client.store.reconcile(client.task_id,client.device['id'])['execution']
    if failure!='unconfirmed':
        client.store.acknowledge_stopped(client.task_id,client.device['id'],old['generation'],old['run_key'])
    runner._reject_agent_receipt('agent-test',client.task_id,'已保留旧回执',ProcessResult(device_label='test',task_count=0,mention_count=0))
    repo.update_task_status(client.task_id,'open','用户要求重试')
    if failure=='network':
        def unavailable(*args):raise OSError('fixture offline')
        client.reconcile_task_execution=unavailable
    elif failure=='stale_inbox':
        original=client.get_inbox
        def stale():
            inbox=original();inbox['tasks'][0]['status_version']-=1;return inbox
        client.get_inbox=stale
    runner.process_once()
    assert not executor.calls
    assert runner.state.get_task_delivery('agent-test',client.task_id)['stage']=='agent_result_rejected'
