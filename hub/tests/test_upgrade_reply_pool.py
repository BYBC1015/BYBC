import threading
from types import SimpleNamespace

from codex_bridge.task_pool import DurableTaskPool
from test_agent_runtime import config_for
from test_task_pool import until
from test_execution_leases import lease_task, RESULT  # noqa: F401
from test_controller_followups import dispatch
from codex_hub.execution_leases import ExecutionStore


def test_two_user_reply_slots_stay_available_beside_writer_and_background_summary(tmp_path):
    release = threading.Event()
    started = []
    common = dict(project_slug='agent-test', assigned_agent_kind='controller', conversation_id=10,
                  execution_mode='isolated', priority='normal')
    tasks = [dict(common, id=1, controller_read_only=False),
             dict(common, id=3, controller_read_only=True, work_stage='delivery_summary')]

    def factory(task):
        def run():
            started.append(task['id'])
            assert release.wait(15)
            return SimpleNamespace(messages=[])
        return SimpleNamespace(process_once=run, state=SimpleNamespace(task_deliveries={}))

    pool = DurableTaskPool(config_for(tmp_path), SimpleNamespace(get_inbox=lambda: {'tasks': list(tasks)}),
                           capacity=1, lane='controller', runner_factory=factory)
    try:
        until(pool, lambda: set(started) == {1, 3})
        tasks.extend([dict(common, id=2, controller_read_only=False, priority='high'),
                      *[dict(common, id=i, controller_read_only=True, priority='high',
                             work_stage='message_response') for i in (4, 5, 6)],
                      dict(common, id=7, controller_read_only=True, work_stage='delivery_summary')])
        until(pool, lambda: {4, 5}.issubset(started))
        assert set(started) == {1, 3, 4, 5}
        assert 2 not in pool.active and 6 not in pool.active and 7 not in pool.active
    finally:
        release.set()
        pool.close()


def test_main_work_references_only_a_completed_fast_answer(client, repo, lease_task, monkeypatch):
    data = lease_task
    first = dispatch(repo, data, '先安排本地修改')
    later = dispatch(repo, data, '修改为蓝色并保留原尺寸', room=first['conversation_id'])
    reply_id = repo.connection.execute('SELECT reply_task_id FROM hub_controller_message_responses WHERE source_task_id=?',
                                      (later['id'],)).fetchone()[0]
    assert reply_id != later['id']
    assert '本条消息已有独立快速答复' not in data['agents'].prompt(later)
    monkeypatch.setattr('codex_hub.model_policy.ensure_task_choice', lambda *args: {})
    executions = ExecutionStore(repo)
    run = executions.acquire(reply_id, data['device']['id'], 'confirmed-fast-answer')['execution']
    executions.start(reply_id, data['device']['id'], run['generation'], run['run_key'])
    executions.complete(reply_id, data['device']['id'], run['generation'], run['run_key'], **RESULT)
    prompt = data['agents'].prompt(repo.get_task(later['id']))
    assert '本条消息已有独立快速答复' in prompt
    assert '不能当作原工作已完成' in prompt
    assert repo.get_task(later['id'])['status'] == 'open'
