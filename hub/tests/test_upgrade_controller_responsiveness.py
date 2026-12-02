"""Burst replies and bounded blocked recovery, with no live model calls."""
import json

import pytest

from codex_hub import completion_followups as followups
from codex_hub.controller_followups import queue_controller_message_response, read_only_context
from codex_hub.execution_leases import ExecutionConflict, ExecutionStore
from codex_hub.task_resubmissions import blocked_recovery_snapshot
from test_completion_followups import another, finish, notices
from test_controller_followups import dispatch
from test_execution_leases import lease_task, start
from test_work_delivery import upload_result
from test_agents import token_headers


def responses(repo):
    return [dict(r) for r in repo.connection.execute('SELECT * FROM hub_controller_message_responses ORDER BY source_task_id')]


def diagnoses(repo):
    return [dict(r) for r in repo.connection.execute("SELECT * FROM tasks WHERE work_stage='blocked_diagnosis' ORDER BY id")]


def test_burst_preserves_every_message_and_only_queued_writers_get_second_turn(client,repo,lease_task):
    d=lease_task
    first=dispatch(repo,d,'制作一张蓝色海报',key='burst-first-message')
    room=first['conversation_id']
    texts=['把背景改为白色','保留原来的主标题','加入日期但别改变构图']
    sources=[dispatch(repo,d,text,room=room,key=f'burst-following-{i}') for i,text in enumerate(texts)]
    question=dispatch(repo,d,'进度怎么样了？',room=room,key='burst-status-message')
    rows=responses(repo)
    assert len(rows)==5 and rows[0]['reply_task_id']==first['id']
    assert rows[-1]['reply_task_id']==question['id']
    assert [repo.get_task(t['id'])['description'] for t in sources]==texts
    for task,row in zip(sources,rows[1:4]):
        reply=repo.get_task(row['reply_task_id'])
        assert reply['id']!=task['id'] and reply['controller_read_only']==1
        assert reply['work_stage']=='message_response' and reply['description']==task['description']
        assert reply['assigned_agent_id']==task['assigned_agent_id']==d['controller']['id']
        receipt=repo.get_entry(row['receipt_entry_id'])
        metadata=json.loads(receipt['metadata_json'])
        assert metadata['reply_task_id']==reply['id'] and metadata['source_task_id']==task['id']
        original=repo.get_entry(metadata['reply_to_entry_id'])
        assert original['author_type']=='user' and original['body_markdown']==task['description']
        assert not task['controller_read_only'] and task['status']=='open'
    before=repo.connection.total_changes
    retry=dispatch(repo,d,texts[0],room=room,key='burst-following-0')
    assert retry['id']==sources[0]['id'] and responses(repo)==rows
    assert repo.connection.total_changes==before


def test_receipt_transaction_failure_rolls_back_original_and_helper_and_can_retry(client,repo,lease_task,monkeypatch):
    d=lease_task;first=dispatch(repo,d,'安排一项工作')
    db=repo.connection
    counts=lambda: tuple(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in
        ('tasks','entries','hub_agent_dispatches','hub_controller_message_responses'))
    before=counts();original=repo.create_entry
    def fail_receipt(*args,**kwargs):
        if 'controller_receipt' in kwargs.get('metadata_json',''):
            raise RuntimeError('receipt storage unavailable')
        return original(*args,**kwargs)
    monkeypatch.setattr(repo,'create_entry',fail_receipt)
    with pytest.raises(RuntimeError,match='receipt storage'):
        dispatch(repo,d,'修改为金色',room=first['conversation_id'],key='atomic-receipt-retry')
    assert counts()==before
    monkeypatch.setattr(repo,'create_entry',original)
    dispatch(repo,d,'修改为金色',room=first['conversation_id'],key='atomic-receipt-retry')
    assert len(responses(repo))==2


def test_receipts_require_transaction_and_do_not_recurse(client,repo,lease_task):
    first=dispatch(repo,lease_task,'制作海报')
    second=dispatch(repo,lease_task,'保留标题',room=first['conversation_id'])
    row=responses(repo)[-1];reply=repo.get_task(row['reply_task_id'])
    with pytest.raises(RuntimeError,match='transaction'):
        queue_controller_message_response(repo,second['id'])
    with repo.connection:
        repo.connection.execute('BEGIN IMMEDIATE')
        assert not queue_controller_message_response(repo,second['id'])['created']
        assert queue_controller_message_response(repo,reply['id']) is None
    finish(repo,{**lease_task,'task':reply})
    assert repo.connection.execute('SELECT COUNT(*) FROM hub_completion_events').fetchone()[0]==0
    assert diagnoses(repo)==[]
    assert len(responses(repo))==2 and repo.get_task(second['id'])['status']=='open'


@pytest.mark.parametrize('state',['open','claimed','in_progress','cancelled_running','uncertain'])
def test_real_ordering_blockers_get_fast_answer_without_starting_writer(client,repo,lease_task,state):
    d=lease_task;first=dispatch(repo,d,'制作海报');store=ExecutionStore(repo)
    if state in {'in_progress','cancelled_running','uncertain'}:
        start(store,{**d,'task':first})
        if state=='cancelled_running':repo.update_task_status(first['id'],'cancelled','用户取消但尚未确认停止')
        if state=='uncertain':
            db=repo.connection
            db.execute("UPDATE hub_task_executions SET state='uncertain' WHERE task_id=?",(first['id'],))
            db.execute("UPDATE tasks SET status='blocked' WHERE id=?",(first['id'],));db.commit()
    elif state=='claimed':repo.update_task_status(first['id'],'claimed')
    second=dispatch(repo,d,'保留标题再调整颜色',room=first['conversation_id'])
    reply=repo.get_task(responses(repo)[-1]['reply_task_id'])
    assert reply['id']!=second['id']
    with pytest.raises(ExecutionConflict):
        store.acquire(second['id'],d['device']['id'],'blocked-writer-must-wait')
    assert store.acquire(reply['id'],d['device']['id'],'fast-reply-is-independent')['execution']['state']=='prepared'
    if state=='uncertain':
        context=d['agents'].context(reply)
        prior=next(x for x in context['current_work'] if x['id']==first['id'])
        assert prior['latest_execution']['state']=='uncertain' and prior['requires_reconciliation']


def test_other_room_and_finished_writer_do_not_duplicate_answers(client,repo,lease_task):
    d=lease_task;first=dispatch(repo,d,'安排一个工作');finish(repo,{**d,'task':first})
    second=dispatch(repo,d,'继续修改',room=first['conversation_id'])
    third=dispatch(repo,d,'其他对话独立安排')
    assert all(r['reply_task_id']==r['source_task_id'] for r in responses(repo))
    assert second['conversation_id']!=third['conversation_id']


def test_fast_prompt_is_specific_readonly_and_does_not_claim_attachment_read(client,repo,lease_task):
    d=lease_task;first=dispatch(repo,d,'设计封面')
    source=dispatch(repo,d,'请按新资料调整标题为春光',room=first['conversation_id'])
    reply=repo.get_task(responses(repo)[-1]['reply_task_id'])
    prompt=d['agents'].prompt(reply)
    assert '请按新资料调整标题为春光' in prompt
    assert '不得只回复' in prompt and '未读取附件内容时不得声称看过' in prompt
    assert '不委派、不修改' in prompt and '不得把拟安排说成已经落实' in prompt
    context=d['agents'].context(reply)
    assert context['team']==[] and context['attachments']==[] and context['experiences']==[]
    assert context['message_response']['id']==source['id']


def test_model_choice_is_reused_without_running_allocator(client,repo,lease_task,monkeypatch):
    from codex_hub.model_policy import freeze_choice, task_choice
    d=lease_task;first=dispatch(repo,d,'安排第一项');db=repo.connection
    original=repo.create_entry_with_attachments
    choice={'model':'test-device-model','reasoning_effort':'medium','source':'user','reason':'explicit'}
    def attach_choice(*args,**kwargs):
        result=original(*args,**kwargs)
        freeze_choice(db,kwargs['task_id'],choice)
        return result
    monkeypatch.setattr(repo,'create_entry_with_attachments',attach_choice)
    def forbidden(*args,**kwargs):raise AssertionError('must not allocate a second model')
    monkeypatch.setattr('codex_hub.model_policy.select_model',forbidden)
    task=dispatch(repo,d,'现在改为金色',room=first['conversation_id'])
    assert task_choice(db,task['id'])==task_choice(db,responses(repo)[-1]['reply_task_id'])==choice


def test_confirmed_blocked_result_routes_once_to_writable_controller_diagnosis(repo,lease_task):
    d=lease_task;run,result=finish(repo,d,status='blocked')
    tasks=diagnoses(repo);assert len(tasks)==1
    diagnosis=tasks[0]
    assert diagnosis['controller_read_only']==0 and diagnosis['assigned_agent_id']==d['controller']['id']
    assert diagnosis['conversation_id']==repo.get_task(d['task']['id'])['conversation_id']
    assert '总控已接手诊断阻塞' in notices(repo)[0]['body_markdown']
    assert repo.get_task(d['task']['id'])['status']=='blocked'
    assert finish(repo,d,run=run,status='blocked')[1]['replayed']
    assert len(diagnoses(repo))==1
    prompt=d['agents'].prompt(diagnosis)
    assert '不发送邮件' in prompt and '退出已确认仅证明进程停止' in prompt and '最多使用一次' in prompt
    finish(repo,{**d,'task':diagnosis},status='blocked')
    assert len(diagnoses(repo))==1
    assert repo.connection.execute('SELECT COUNT(*) FROM hub_completion_events').fetchone()[0]==1


@pytest.mark.parametrize('started',[False,True])
def test_late_artifacts_update_single_diagnosis_without_new_model_turn(client,repo,settings,lease_task,started):
    d=lease_task;run,_=finish(repo,d,status='blocked');task=diagnoses(repo)[0]
    snapshot=followups.summary_events(repo.connection,task['id'])
    if started:start(ExecutionStore(repo),{**d,'task':task},'diagnosis-now-running')
    for i in range(3):
        response=upload_result(client,repo,d,run,name=f'blocked-{i}.md',body=f'# note {i}'.encode(),
            key=f'{i:064x}',reference=f'output/blocked-{i}.md')
        assert response.status_code==200,response.text
    assert len(diagnoses(repo))==len(notices(repo))==1
    assert '3 个成果文件' in notices(repo)[0]['body_markdown']
    events=followups.summary_events(repo.connection,task['id'])
    if started:assert events==snapshot
    else:assert len(events[0]['artifacts'])==3


def link_revision(repo,source,target,successor):
    repo.connection.execute('''INSERT INTO hub_task_amendments
        (source_task_id,target_task_id,next_task_id,request_key,payload_hash,instruction,mode,created_at)
        VALUES (?,?,?,?,?,?,?,?)''',(source['id'],target['id'],successor['id'],f'recovery-{successor["id"]}',
                                    'test','核对已有结果后恢复','queued','2026-12-02T00:00:00Z'))
    repo.connection.commit()


def test_failed_continuation_keeps_one_diagnosis_for_entire_revision_chain(repo,lease_task):
    d=lease_task;finish(repo,d,status='blocked');diagnosis=diagnoses(repo)[0]
    successor=another(repo,d);link_revision(repo,diagnosis,d['task'],successor['task'])
    finish(repo,successor,status='blocked')
    assert len(diagnoses(repo))==1 and len(notices(repo))==1
    assert blocked_recovery_snapshot(repo,successor['task']['id'])['root_task_id']==d['task']['id']
    assert f"任务 #{successor['task']['id']}" in notices(repo)[0]['body_markdown']


@pytest.mark.parametrize('state',['running','uncertain','stopped','no_execution'])
def test_unconfirmed_or_no_completion_never_auto_dispatches_writable_diagnosis(repo,lease_task,state):
    d=lease_task;db=repo.connection
    if state!='no_execution':
        start(ExecutionStore(repo),d)
        db.execute('UPDATE hub_task_executions SET state=? WHERE task_id=?',(state,d['task']['id']))
    db.execute("UPDATE tasks SET status='blocked' WHERE id=?",(d['task']['id'],));db.commit()
    with db:
        db.execute('BEGIN IMMEDIATE')
        assert followups.queue_completion_followup(repo,d['task']['id']) is None
    assert diagnoses(repo)==[]
    if state!='stopped':assert not blocked_recovery_snapshot(repo,d['task']['id'])['eligible']


def test_diagnosis_guard_rechecks_status_version_successors_and_scope(repo,lease_task):
    d=lease_task;finish(repo,d,status='blocked');diag=diagnoses(repo)[0];db=repo.connection
    guard=followups.require_blocked_diagnosis_action
    guard(db,diag,'revise',d['task']['id'])
    for action,target in [('delegate',None),('revise',diag['id']),('status',d['task']['id'])]:
        with pytest.raises(ExecutionConflict):guard(db,diag,action,target)
    db.execute('UPDATE tasks SET status_version=status_version+1 WHERE id=?',(d['task']['id'],))
    with pytest.raises(ExecutionConflict,match='版本'):guard(db,diag,'revise',d['task']['id'])
    db.rollback()
    successor=another(repo,d);link_revision(repo,diag,d['task'],successor['task'])
    with pytest.raises(ExecutionConflict,match='一次'):guard(db,diag,'revise',d['task']['id'])


def test_diagnostic_notice_failure_keeps_result_and_retries_atomically(repo,lease_task,monkeypatch):
    original=repo.create_entry
    def fail(*args,**kwargs):
        if 'blocked_diagnosis' in kwargs.get('metadata_json',''):raise RuntimeError('notice disk full')
        return original(*args,**kwargs)
    monkeypatch.setattr(repo,'create_entry',fail)
    _,result=finish(repo,lease_task,status='blocked')
    assert result['accepted'] and result['execution']['state']=='completed' and diagnoses(repo)==[]
    assert repo.connection.execute('SELECT COUNT(*) FROM hub_blocked_diagnostics').fetchone()[0]==0
    monkeypatch.setattr(repo,'create_entry',original)
    followups.retry_completion_followups(repo,lease_task['device']['id'],clock=lambda:float('inf'))
    assert len(diagnoses(repo))==len(notices(repo))==1


def test_schema_restart_and_readonly_prompts_preserve_durable_records(repo,lease_task):
    finish(repo,lease_task,status='blocked');db=repo.connection
    before=[dict(row) for row in db.execute('SELECT * FROM hub_blocked_diagnostics')]
    followups.initialize_completion_followups(db);followups.initialize_completion_followups(db)
    assert [dict(row) for row in db.execute('SELECT * FROM hub_blocked_diagnostics')]==before
    changes=db.total_changes
    lease_task['agents'].prompt(diagnoses(repo)[0])
    assert db.total_changes==changes


def test_diagnosis_endpoint_one_revision_and_idempotent_request_replays(client,repo,lease_task):
    d=lease_task;finish(repo,d,status='blocked');diag=diagnoses(repo)[0]
    run=start(ExecutionStore(repo),{**d,'task':diag},'diagnosis-endpoint-proof')
    path=f"/api/projects/{d['project']['slug']}/tasks/{diag['id']}"
    headers=token_headers(repo,d['device'])
    payload={'target_task_id':d['task']['id'],'instruction':'依据已核验的本地文件修复标题',
             'request_key':'blocked-recovery-original','execution':run}
    first=client.post(path+'/revise',headers=headers,json=payload)
    assert first.status_code==200,first.text
    count=repo.connection.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]
    for key in ('blocked-recovery-original','blocked-recovery-alias'):
        again=client.post(path+'/revise',headers=headers,json={**payload,'request_key':key})
        assert again.status_code==200 and again.json()==first.json()
    duplicate=client.post(path+'/revise',headers=headers,json={**payload,'request_key':'blocked-recovery-second',
                                                            'instruction':'再额外重做一次'})
    assert duplicate.status_code==409,duplicate.text
    delegated=client.post(path+'/delegate',headers=headers,json={'assigned_agent_id':d['worker']['id'],
        'title':'独立重做','description':'绕开原修订链','request_key':'diagnosis-cannot-delegate','execution':run})
    assert delegated.status_code==409,delegated.text
    assert repo.connection.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]==count


@pytest.mark.parametrize('change',['uncertain','version','successor','foreign_target'])
def test_diagnosis_endpoint_revalidates_current_exit_and_scope(client,repo,lease_task,change):
    d=lease_task;finish(repo,d,status='blocked');diag=diagnoses(repo)[0];db=repo.connection
    run=start(ExecutionStore(repo),{**d,'task':diag},'diagnosis-revalidate-proof')
    target=d['task']['id']
    if change=='uncertain':
        db.execute("UPDATE hub_task_executions SET state='uncertain' WHERE task_id=?",(target,));db.commit()
    elif change=='version':
        db.execute('UPDATE tasks SET status_version=status_version+1 WHERE id=?',(target,));db.commit()
    else:
        other=another(repo,d)
        if change=='successor':link_revision(repo,d['task'],d['task'],other['task'])
        else:target=other['task']['id']
    before=db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]
    response=client.post(f"/api/projects/{d['project']['slug']}/tasks/{diag['id']}/revise",
        headers=token_headers(repo,d['device']),json={'target_task_id':target,'instruction':'不能重放',
            'request_key':'diagnosis-recheck-request','execution':run})
    assert response.status_code==409,response.text
    assert db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]==before


def test_completed_quick_response_is_visible_to_original_writer_without_repeating_receipt(client,repo,lease_task):
    d=lease_task;first=dispatch(repo,d,'制作封面')
    second=dispatch(repo,d,'改用蓝色并保留标题',room=first['conversation_id'])
    reply=repo.get_task(responses(repo)[-1]['reply_task_id'])
    finish(repo,{**d,'task':reply})
    prompt=d['agents'].prompt(repo.get_task(second['id']))
    assert '已有独立快速答复' in prompt and '本轮仍须完成实质安排和工作' in prompt
    assert '无需重复先前的接收解释' in prompt
    assert repo.get_task(second['id'])['status']=='open'
