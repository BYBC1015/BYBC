from test_agents import team  # noqa: F401
from codex_hub.execution_context import select_experiences


def test_reopened_work_retires_success_for_worker_and_controller_without_erasing_history(repo,team):
    project,_,_,store,controller,worker,_=team
    task=repo.create_task(project['id'],'验证图片上传',assigned_agent_id=worker['id'])
    repo.update_task_status(task['id'],'done','图片上传通过',{'worked':'核对图片哈希','next_time':'保留回执'})
    original=store.experiences(project['id'],worker['id'])[0]
    repo.update_task_status(task['id'],'open','用户指出还有上传问题')
    assert store.experiences(project['id'],worker['id'])==[]
    assert store.experiences(project['id'],controller['id'])==[]
    assert store.experiences(project['id'],worker['id'],history=True)[0]['id']==original['id']
    repo.update_task_status(task['id'],'review','补做上传回归')
    revised=store.experiences(project['id'],worker['id'])[0]
    assert revised['revision']==2 and revised['verification']=='needs_review'
    assert revised['worked']=='核对图片哈希' and revised['next_time']=='保留回执'


def test_repeated_outcome_after_reopening_creates_one_new_revision(repo,team):
    project,_,_,store,_,worker,_=team
    task=repo.create_task(project['id'],'连接恢复',assigned_agent_id=worker['id'])
    for index in range(2):
        repo.update_task_status(task['id'],'blocked','连接尚未恢复',{'failed':'连接超时'})
        repo.update_task_status(task['id'],'blocked','连接尚未恢复',{'failed':'连接超时'})
        assert len(store.experiences(project['id'],worker['id'],history=True))==index+1
        if index==0:repo.update_task_status(task['id'],'open')
    assert store.experiences(project['id'],worker['id'])[0]['revision']==2


def test_prompt_ignores_own_task_and_stale_outcomes_even_after_direct_requeue(repo,team):
    project,_,_,store,_,worker,_=team
    old=repo.create_task(project['id'],'图片上传',assigned_agent_id=worker['id'])
    current=repo.create_task(project['id'],'图片上传修复',assigned_agent_id=worker['id'])
    for task in [old,current]:repo.update_task_status(task['id'],'done','图片上传经过验证')
    assert [item['task_id'] for item in store.relevant_experiences(repo.get_task(current['id']))]==[old['id']]
    repo.connection.execute("UPDATE tasks SET status='open' WHERE id=?",(old['id'],));repo.connection.commit()
    assert store.relevant_experiences(repo.get_task(current['id']))==[]


def test_equivalent_lessons_do_not_fill_the_context_budget():
    duplicate=dict(summary='upload receipt',worked='check id',failed='',next_time='keep receipt',verification='accepted')
    records=[dict(duplicate,id=i,task_id=i,revision=1) for i in range(10,16)]
    records.append(dict(id=1,task_id=1,summary='upload receipt',worked='hash verification',verification='accepted'))
    selected=select_experiences(records,'upload')
    assert [item['id'] for item in selected]==[15,1]
    assert len(records)==7


def test_unreviewed_keyword_density_cannot_crowd_out_relevant_accepted_evidence():
    records=[dict(id=i, task_id=i, verification='needs_review', outcome='blocked',
                  summary='upload receipt network recovery', failed=f'failure {i}') for i in range(10,16)]
    records += [dict(id=1, task_id=1, verification='accepted', summary='upload', worked='hash validation'),
                dict(id=2, task_id=2, verification='accepted', summary='music sound design')]
    selected=select_experiences(records,'upload receipt network recovery')
    assert selected[0]['id']==1
    assert all(item['id']!=2 for item in selected)
    assert 1 <= sum(item['verification']=='needs_review' for item in selected) <= 2
    assert len(selected)<=4


def test_zero_experience_budget_or_limit_produces_no_context():
    record=dict(id=1,verification='accepted',summary='upload')
    assert select_experiences([record],'upload',limit=0)==[]
    assert select_experiences([record],'upload',budget=0)==[]
