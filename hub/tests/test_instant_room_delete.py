import asyncio
import json
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from test_instant_chat import BASE, message, streamed, wait_turn
from test_instant_attachments import picture, upload
from test_workspace_settings_api import login


def test_delete_is_owned_idempotent_and_fences_old_submissions(app, repo):
    calls=[]
    def respond(request):
        calls.append(json.loads(request.content))
        return streamed('保留或删除')
    app.state.settings.instant_openai_api_key='fixture'
    app.state.instant_chat.transport=httpx.MockTransport(respond)
    with TestClient(app) as client:
        headers=login(client)
        image=upload(client,headers).json()['attachment']['id']
        first={**message(),'attachments':[image]}
        other={**message('另外一段','another-delete-test'),'room':'keep-other-room','attachments':[image]}
        for data in [first,other]:
            assert client.post(BASE+'/turns',headers=headers,json=data).status_code==202
            wait_turn(client,data['request_key'])
        path=BASE+'/rooms/'+first['room']
        assert client.delete(path).status_code==403
        repo.connection.execute("""INSERT INTO users(username,password_hash,role,created_at,updated_at)
            SELECT 'other-user',password_hash,'member',created_at,updated_at FROM users WHERE username='owner'""")
        repo.connection.commit()
        client.post('/login',data={'username':'other-user','password':'owner-password'})
        csrf=client.get(BASE+'/preferences').json()['csrf']
        assert client.delete(path,headers={'X-CSRF-Token':csrf}).status_code==200
        headers=login(client)
        assert len(client.get(BASE,params={'room':first['room']}).json()['turns'])==1
        for _ in range(2): assert client.delete(path,headers=headers).json()['deleted'] is True
        assert client.get(BASE,params={'room':first['room']}).status_code==410
        assert client.get(BASE+'/turns/'+first['request_key']).status_code==404
        assert client.post(BASE+'/turns',headers=headers,json=first).status_code==410
        assert client.post(BASE+'/turns',headers=headers,json={**first,'request_key':'late-old-request'}).status_code==410
        state=client.get(BASE+'/rooms',params={'known':first['room']+','+other['room']}).json()
        assert state['deleted_rooms']==[first['room']]
        assert [r['room'] for r in state['rooms']]==[other['room']]
        assert client.get(BASE+'/attachments/'+image+'/content').status_code==200
        assert client.get(BASE,params={'room':other['room']}).json()['turns'][0]['attachments'][0]['id']==image
        assert len(calls)==2
        assert repo.connection.execute('PRAGMA foreign_key_check').fetchall()==[]
        assert client.get(BASE+'/rooms',params={'known':','.join(['valid-room-key']*81)}).status_code==422


def test_running_reply_is_not_deleted_or_cancelled(app):
    async def respond(request):
        await asyncio.sleep(.3)
        return streamed('完成')
    app.state.settings.instant_openai_api_key='fixture'
    app.state.instant_chat.transport=httpx.MockTransport(respond)
    with TestClient(app) as client:
        headers=login(client)
        data=message()
        client.post(BASE+'/turns',headers=headers,json=data)
        path=BASE+'/rooms/'+data['room']
        assert client.delete(path,headers=headers).status_code==409
        assert wait_turn(client,data['request_key'])['state']=='done'
        assert client.delete(path,headers=headers).status_code==200


def test_slow_upload_does_not_block_another_upload(app, repo):
    # Both streams use the real upload route, with no model calls and bounded image inputs.
    with TestClient(app) as client:
        login(client)
        owner=repo.get_user_by_username('owner')
        session=repo.create_session(owner['id'])
    async def scenario():
        started=asyncio.Event();release=asyncio.Event()
        async def slow_body():
            raw=picture()
            yield raw[:8]
            started.set()
            await release.wait()
            yield raw[8:]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://fixture') as client:
            client.cookies.set(app.state.settings.session_cookie_name,session.raw)
            client.cookies.set(app.state.settings.csrf_cookie_name,session.csrf)
            headers={'X-CSRF-Token':session.csrf,'X-File-Name':quote('测试.png'),'Content-Type':'application/octet-stream'}
            slow=asyncio.create_task(client.post(BASE+'/attachments/slow-upload-fixture',headers=headers,content=slow_body()))
            await asyncio.wait_for(started.wait(),2)
            try:
                fast=await asyncio.wait_for(client.post(BASE+'/attachments/fast-upload-fixture',headers=headers,content=picture(color='blue')),2)
                assert fast.status_code==200
                assert not slow.done()
            finally:
                release.set()
                assert (await slow).status_code==200
    asyncio.run(scenario())
