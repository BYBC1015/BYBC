import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from test_workspace_settings_api import login


BASE = '/api/instant-chat'
ROOM = 'test-private-room'


def message(text='请记住四月', key='test-request-one', choice='gpt-6-astra'):
    return dict(room=ROOM, request_key=key, choice=choice, effort='max', text=text)


def streamed(answer, responses=True):
    if responses:
        packets=[{'type':'response.output_text.delta','delta':answer},
                 {'type':'response.completed','response':{'status':'completed','output':[
                     {'type':'message','content':[{'type':'output_text','text':answer}]}]}}]
        return httpx.Response(200,text=''.join('data: '+json.dumps(p)+'\n\n' for p in packets))
    packets = [{'choices':[{'delta':{'reasoning_content':'hidden'}}]},
               {'choices':[{'delta':{'content':answer}, 'finish_reason':'stop'}]}]
    return httpx.Response(200, text=''.join('data: ' + json.dumps(p) + '\n\n' for p in packets) + 'data: [DONE]\n\n')


def wait_turn(client, key):
    for _ in range(120):
        receipt = client.get(BASE+'/turns/'+key).json()['turn']
        if receipt['state'] != 'running':
            return receipt
        time.sleep(.025)
    pytest.fail('instant reply did not settle')


def test_preset_switch_context_and_duplicate_receipt(app, repo):
    calls = []
    def respond(request):
        calls.append((request.url.host, json.loads(request.content)))
        return streamed('四月',request.url.path.endswith('/responses'))
    app.state.instant_chat.transport = httpx.MockTransport(respond)
    with TestClient(app) as client:
        headers = login(client)
        for choice in ['deepseek','gpt-6-astra']:
            pref = client.put(BASE+'/preferences', headers=headers, json=dict(choice=choice, effort='max',api_key='test-only'))
            assert pref.status_code == 200 and 'test-only' not in pref.text
        first = message()
        original = client.post(BASE+'/turns', headers=headers, json=first)
        assert original.status_code in (200,202)
        one = wait_turn(client, first['request_key'])
        assert one['answer'] == '四月' and one['state'] == 'done'
        assert client.post(BASE+'/turns', headers=headers, json=first).json()['turn']['id'] == one['id']
        assert client.post(BASE+'/turns', headers=headers, json={**first,'text':'冲突'}).status_code == 409
        second = message('刚才说的是哪个月？', 'test-request-two', 'deepseek')
        assert client.post(BASE+'/turns', headers=headers, json=second).status_code == 202
        assert wait_turn(client, second['request_key'])['answer'] == '四月'
        state = client.get(BASE).json()
        assert state['default_choice']=='gpt-6-astra' and state['default_effort']=='max'
        assert [t['choice'] for t in state['turns']]==['gpt-6-astra','deepseek']
        assert [host for host,_ in calls]==['api.openai.com','api.deepseek.com']
        assert calls[0][1]['reasoning']['effort']=='max'
        assert calls[1][1]['messages']==[{'role':'user','content':first['text']},
            {'role':'assistant','content':'四月'},{'role':'user','content':second['text']}]
        assert not repo.connection.execute('SELECT 1 FROM tasks').fetchone()
        assert not repo.connection.execute('SELECT 1 FROM entries').fetchone()


def test_auth_keys_isolation_and_shared_quota(app, repo):
    app.state.settings.instant_openai_api_key = 'hub-test-only'
    app.state.settings.server_ai_max_requests_per_day = 1
    app.state.instant_chat.transport = httpx.MockTransport(lambda _: streamed('ok'))
    with TestClient(app) as client:
        assert client.get(BASE).status_code == 401
        headers = login(client)
        assert client.get(BASE+'/preferences').json()['default_choice'] == 'gpt-6-astra'
        assert client.put(BASE+'/preferences',json={'choice':'deepseek'}).status_code == 403
        for bad in [{'choice':[]},{'room':'..'},{'effort':'invented'},{'text':' '}]:
            assert client.post(BASE+'/turns',headers=headers,json={**message(),**bad}).status_code == 422
        assert client.post(BASE+'/turns',headers=headers,json=message(choice='deepseek')).status_code == 422
        assert client.post(BASE+'/turns',headers=headers,json=message()).status_code==202
        assert wait_turn(client, 'test-request-one')['state']=='done'
        assert client.post(BASE+'/turns',headers=headers,json=message(key='test-other-request')).status_code==429
        repo.connection.execute("""INSERT INTO users(username,password_hash,role,created_at,updated_at)
              SELECT 'another-user',password_hash,'member',created_at,updated_at FROM users WHERE username='owner'""")
        repo.connection.commit()
        assert client.post('/login', data={'username':'another-user','password':'owner-password'},
                           follow_redirects=False).status_code == 303
        assert client.get(BASE+'/turns/test-request-one').status_code == 404
        assert client.get(BASE+'?room='+ROOM).json()['turns'] == []
        assert not any(entry['ready'] for entry in client.get(BASE+'/preferences').json()['choices'])


def test_failure_and_interrupted_stream_do_not_replay(app):
    responses = [httpx.Response(429, text='sensitive upstream error'),
                 httpx.Response(200,text='data: {"type":"response.output_text.delta","delta":"部分回复"}\n\n')]
    app.state.settings.instant_openai_api_key = 'fixture-key'
    app.state.instant_chat.transport = httpx.MockTransport(lambda _: responses.pop(0))
    with TestClient(app) as client:
        headers = login(client)
        for index in range(2):
            data = message(key=f'error-request-{index}')
            assert client.post(BASE+'/turns',headers=headers,json=data).status_code==202
            receipt = wait_turn(client, data['request_key'])
            assert receipt['state'] == 'error' and 'sensitive' not in receipt['error']
            if index: assert receipt['answer'] == '部分回复'
            assert client.post(BASE+'/turns',headers=headers,json=data).json()['turn']==receipt
        assert not responses


def test_simultaneous_submit_and_restart_receipts(app, repo):
    calls = []
    async def delayed(request):
        calls.append(1)
        await asyncio.sleep(.25)
        return streamed('ok')
    app.state.settings.instant_openai_api_key = 'fixture-key'
    app.state.instant_chat.transport = httpx.MockTransport(delayed)
    with TestClient(app) as client:
        headers = login(client)
        one = client.post(BASE+'/turns',headers=headers,json=message()).json()['turn']
        assert client.post(BASE+'/turns',headers=headers,json=message()).json()['turn']['id'] == one['id']
        assert client.post(BASE+'/turns',headers=headers,json=message(key='concurrent-key')).status_code==409
        wait_turn(client,one['request_key'])
        repo.connection.execute("UPDATE hub_instant_turns SET state='running',touched=0 WHERE id=?", (one['id'],))
        repo.connection.commit()
        recovered=client.get(BASE+'?room='+ROOM).json()['turns'][0]
        assert recovered['state']=='interrupted' and recovered['answer']=='ok'
        assert len(calls)==1


def test_bound_connection_offline_device_fence_and_stream_receipts(app,repo):
    from codex_bridge.instant_chat_worker import handle

    def device(name):
        dev=repo.create_device(name)
        token=repo.create_api_token(device_id=dev['id'],name='instant fixture')
        return dev['id'],{'authorization':'Bearer '+token.raw}
    owner_device, allowed=device('owner-computer')
    _,other=device('unrelated-computer')
    app.state.instant_chat.openai_device=owner_device
    with TestClient(app) as client:
        headers=login(client)
        client.put(BASE+'/preferences',headers=headers,json=dict(choice='gpt-6-astra',effort='max',api_key='fixture-secret'))
        assert client.post(BASE+'/turns',headers=headers,json=message()).status_code==424
        assert client.post(BASE+'/device/claim',headers=other,json={}).status_code==403
        assert client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True}).json()=={'job':None}
        assert client.get(BASE+'/preferences').json()['choices'][0]['device_online'] is True
        accepted=client.post(BASE+'/turns',headers=headers,json=message())
        assert accepted.status_code==202 and 'fixture-secret' not in accepted.text
        returned=client.post(BASE+'/device/claim',headers=allowed,json={'image_tools':True})
        assert 'no-store' in returned.headers['cache-control']
        job=returned.json()['job']
        assert client.post(BASE+'/device/claim',headers=allowed,json={}).json()=={'job':None}
        updates=[]
        def capture(request):
            data=json.loads(request.content)
            updates.append(data)
            proxy=client.post(request.url.path,headers=allowed,json=data)
            return httpx.Response(proxy.status_code,content=proxy.content)
        def provider(request):
            assert request.url.host=='api.openai.com' and request.headers['authorization']=='Bearer fixture-secret'
            return streamed('设备已连接')
        async def run():
            async with httpx.AsyncClient(base_url='https://hub.test/',transport=httpx.MockTransport(capture)) as local:
                await handle(local,job,transport=httpx.MockTransport(provider))
        asyncio.run(run())
        assert wait_turn(client,'test-request-one')['answer']=='设备已连接'
        path=BASE+'/device/'+str(job['turn_id'])+'/update'
        assert client.post(path,headers=other,json=updates[-1]).status_code==403
        assert client.post(path,headers=allowed,json={**updates[-1],'claim':'x'*24}).status_code==404
        assert client.post(path,headers=allowed,json=updates[0]).status_code==200
        assert client.get(BASE+'/turns/test-request-one').json()['turn']['state']=='done'
