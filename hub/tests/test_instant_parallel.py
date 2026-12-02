import asyncio
import json
import time

import httpx
from fastapi.testclient import TestClient

from codex_bridge import instant_chat_worker as worker
from codex_hub.instant_openai import IMAGE_TIMEOUT
from test_instant_chat import BASE, message, streamed
from test_workspace_settings_api import login


def connection(app, repo, client):
    device=repo.create_device('parallel-fixture')
    token=repo.create_api_token(device_id=device['id'],name='parallel fixture')
    app.state.instant_chat.openai_device=device['id']
    app.state.settings.instant_openai_api_key='fixture-only'
    device_headers={'Authorization':'Bearer '+token.raw}
    assert client.post(BASE+'/device/claim',headers=device_headers,json={'image_tools':True}).status_code==200
    return device['id'],device_headers,login(client)


def send(client,headers,index):
    data={**message('parallel '+str(index),'parallel-request-'+str(index)), 'room':'parallel-room-'+str(index)}
    response=client.post(BASE+'/turns',headers=headers,json=data)
    assert response.status_code==202
    return response.json()['turn']


def test_queued_turns_do_not_expire_when_other_rooms_are_read_or_sent(app,repo):
    with TestClient(app) as client:
        device,allowed,headers=connection(app,repo,client)
        turns=[send(client,headers,i) for i in range(3)]
        job=client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True}).json()['job']
        assert job['turn_id']==turns[0]['id']
        # Real model work can be silent longer than the old generic 120-second expiry.
        repo.connection.execute('UPDATE hub_instant_turns SET touched=? WHERE id=?',
            (time.time()-app.state.settings.server_ai_request_timeout_seconds-40,job['turn_id']))
        # Queue age is not model runtime: even a long offline wait must not abandon it.
        repo.connection.execute('UPDATE hub_instant_turns SET touched=0 WHERE id IN (?,?)',
            (turns[1]['id'],turns[2]['id']))
        repo.connection.commit()
        send(client,headers,3)
        for i,turn in enumerate(turns):
            receipt=client.get(BASE,params={'room':turn['room']}).json()['turns'][0]
            assert receipt['state']=='running'
            assert receipt['stage']==('reconnecting' if i==0 else 'queued')
        listing=client.get(BASE+'/rooms').json()['rooms']
        assert next(r for r in listing if r['room']==turns[0]['room'])['can_delete'] is False
        assert next(r for r in listing if r['room']==turns[2]['room'])['can_delete'] is True
        assert client.delete(BASE+'/rooms/'+turns[0]['room'],headers=headers).status_code==409
        assert client.delete(BASE+'/rooms/'+turns[2]['room'],headers=headers).status_code==200
        repo.connection.execute('UPDATE hub_instant_image_workers SET seen=0 WHERE device_id=?',(device,))
        repo.connection.commit()
        assert client.get(BASE+'/turns/'+turns[1]['request_key']).json()['turn']['stage']=='waiting_device'
        next_job=client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True}).json()['job']
        assert next_job['turn_id']==turns[1]['id']
        assert client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True}).json()['job']['turn_id']!=turns[2]['id']
        assert client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True}).json()['job'] is None
        assert repo.connection.execute('PRAGMA foreign_key_check').fetchall()==[]


def test_late_terminal_receipt_recovers_original_claim_without_replaying_model(app,repo):
    with TestClient(app) as client:
        _,allowed,headers=connection(app,repo,client)
        turn=send(client,headers,0)
        job=client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True}).json()['job']
        cutoff=max(IMAGE_TIMEOUT,app.state.settings.server_ai_request_timeout_seconds)+121
        repo.connection.execute('UPDATE hub_instant_turns SET touched=? WHERE id=?',(time.time()-cutoff,turn['id']))
        repo.connection.commit()
        assert client.get(BASE+'/turns/'+turn['request_key']).json()['turn']['state']=='interrupted'
        assert client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True}).json()['job'] is None
        path=BASE+'/device/'+str(turn['id'])+'/update'
        result=dict(claim=job['claim'],seq=10,answer='原任务恢复完成',state='done',error='',stage='done')
        assert client.post(path,headers=allowed,json={**result,'claim':'x'*24}).status_code==404
        assert client.post(path,headers=allowed,json={**result,'state':'running'}).json()['accepted'] is False
        assert client.post(path,headers=allowed,json=result).json()['accepted'] is True
        assert client.post(path,headers=allowed,json=result).json()['accepted'] is False
        assert client.post(path,headers=allowed,json={**result,'seq':11,'state':'error'}).json()['accepted'] is False
        receipt=client.get(BASE+'/turns/'+turn['request_key']).json()['turn']
        assert receipt['state']=='done' and receipt['answer']==result['answer']


def test_real_worker_parallel_capacity_and_immediate_queue_handoff(app,repo,monkeypatch,tmp_path):
    with TestClient(app) as client:
        _,allowed,headers=connection(app,repo,client)
        turns=[send(client,headers,i) for i in range(6)]
    async def scenario():
        gates=[asyncio.Event() for _ in turns];started=[];finished=set();claims=[]
        async def upstream(request):
            payload=json.loads(request.content)
            index=int(payload['input'][0]['content'].split()[-1])
            assert payload['input']==[{'role':'user','content':'parallel '+str(index)}]
            started.append(index)
            await gates[index].wait()
            return streamed('result '+str(index))
        original_handle=worker.handle
        async def handle(client,job,**kwargs):
            await original_handle(client,job,transport=httpx.MockTransport(upstream),**kwargs)
            finished.add(job['turn_id'])
        async def available():return True
        monkeypatch.setattr(worker,'available',available)
        monkeypatch.setattr(worker,'handle',handle)
        async def observe(request):
            if request.url.path.endswith('/claim'):claims.append(json.loads(request.content))
        async def until(predicate):
            async with asyncio.timeout(4):
                while not predicate():await asyncio.sleep(.01)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://fixture/',
                                    headers=allowed,event_hooks={'request':[observe]}) as client:
            task=asyncio.create_task(worker.poll(client,outbox=tmp_path/'delivery'))
            try:
                await until(lambda:len(started)==worker.MAX_CONCURRENT_TURNS)
                assert started==[0,1,2,3]
                await until(lambda:any(not c['capacity'] for c in claims))
                assert all(not c['wait'] for c in claims if not c['capacity'])
                gates[2].set()
                await until(lambda:4 in started)
                assert not gates[0].is_set() and not gates[1].is_set() and 5 not in started
                gates[4].set()
                await until(lambda:5 in started)
                for gate in gates:gate.set()
                await until(lambda:len(finished)==len(turns))
                assert sorted(started)==list(range(6))  # exactly one paid request per submitted turn
                rows=repo.connection.execute('SELECT state,answer FROM hub_instant_turns ORDER BY id').fetchall()
                assert [(r['state'],r['answer']) for r in rows]==[('done','result '+str(i)) for i in range(6)]
                assert not list((tmp_path/'delivery').glob('*/delivery.json'))
            finally:
                for gate in gates:gate.set()
                task.cancel();await asyncio.gather(task,return_exceptions=True)
    asyncio.run(scenario())


def test_connection_retry_does_not_retry_stream_disconnect_or_rate_limit():
    from codex_hub.instant_openai import response_updates
    payload=dict(model='gpt-6-astra',messages=[{'role':'user','content':'fixture'}],max_completion_tokens=100)
    async def scenario():
        attempts=[];paid=[]
        def recovering(request):
            attempts.append(1)
            if len(attempts)==1:raise httpx.ConnectError('fixture connection unavailable',request=request)
            paid.append(1)
            return streamed('恢复连接后的唯一结果')
        updates=[u async for u in response_updates('fixture',payload,transport=httpx.MockTransport(recovering))]
        assert updates[-1]['state']=='done' and updates[-1]['answer']=='恢复连接后的唯一结果'
        assert len(attempts)==2 and len(paid)==1
        class LostStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"type":"response.output_text.delta","delta":"partial"}\n\n'
                raise httpx.ReadError('fixture connection lost')
        for response in [httpx.Response(200,stream=LostStream()),httpx.Response(429,json={'error':{'code':'rate_limit_exceeded'}})]:
            calls=[]
            def once(request):calls.append(1);return response
            updates=[u async for u in response_updates('fixture',payload,transport=httpx.MockTransport(once))]
            assert len(calls)==1 and updates[-1]['state'] in ('error','interrupted')
            if response.status_code==200:assert updates[-1]['answer']=='partial'
        attempts=[]
        def offline(request):
            attempts.append(1)
            raise httpx.ConnectTimeout('fixture',request=request)
        updates=[u async for u in response_updates('fixture',payload,transport=httpx.MockTransport(offline))]
        assert len(attempts)==3 and updates[-1]['state']=='interrupted'
        assert '未建立生成连接' in updates[-1]['error']
    asyncio.run(scenario())
