import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from test_instant_chat import BASE, message, streamed, wait_turn
from test_instant_attachments import upload
from test_workspace_settings_api import login


def test_new_room_has_no_previous_text_or_images_and_history_is_private(app, repo):
    calls = []
    def respond(request):
        calls.append(json.loads(request.content))
        return streamed('已完成')
    app.state.settings.instant_openai_api_key = 'fixture-key'
    app.state.instant_chat.transport = httpx.MockTransport(respond)
    with TestClient(app) as client:
        headers = login(client)
        image = upload(client, headers).json()['attachment']['id']
        first = {**message('旧对话独有要求'), 'attachments':[image]}
        assert client.post(BASE+'/turns', headers=headers, json=first).status_code == 202
        wait_turn(client, first['request_key'])
        fresh = 'new-independent-room'
        assert client.get(BASE, params={'room':fresh}).json()['turns'] == []
        second = {**message('全新问题', 'second-room-request'), 'room':fresh}
        assert client.post(BASE+'/turns', headers=headers, json=second).status_code == 202
        wait_turn(client, second['request_key'])
        assert calls[1]['input'] == [{'role':'user', 'content':'全新问题'}]
        listing = client.get(BASE+'/rooms')
        assert 'no-store' in listing.headers['cache-control']
        rooms = listing.json()['rooms']
        assert [r['room'] for r in rooms] == [fresh, first['room']]
        assert [r['title'] for r in rooms] == ['全新问题', '旧对话独有要求']
        assert all(r['turn_count'] == 1 and not r['running'] for r in rooms)
        assert 'fixture-key' not in listing.text and '已完成' not in listing.text
        assert client.get(BASE, params={'room':first['room']}).json()['turns'][0]['attachments'][0]['id'] == image
        assert len(calls) == 2
        repo.connection.execute("""INSERT INTO users(username,password_hash,role,created_at,updated_at)
            SELECT 'second-user',password_hash,'member',created_at,updated_at FROM users WHERE username='owner'""")
        repo.connection.commit()
        assert client.post('/login', data={'username':'second-user','password':'owner-password'}, follow_redirects=False).status_code == 303
        assert client.get(BASE+'/rooms').json()['rooms'] == []
        assert client.get(BASE, params={'room':fresh}).json()['turns'] == []


def test_history_pagination_deduplication_and_image_only_title(app, repo):
    with TestClient(app) as client:
        login(client)
        owner = repo.connection.execute("SELECT id FROM users WHERE username='owner'").fetchone()[0]
        rows = [(owner, f'archive-room-{i:03}', f'archive-key-{i:03}', '' if i == 54 else f'  话题 {i}\n  说明', time.time()) for i in range(55)]
        repo.connection.executemany("""INSERT INTO hub_instant_turns
            (user_id,room,request_key,choice,provider,model,effort,shared_key,question,state,created_at,touched)
            VALUES (?,?,?,'gpt-6-astra','openai','gpt-6-astra','medium',0,?,'done','2026-12-01T01:00:00+00:00',?)""", rows)
        repo.connection.commit()
        first = client.get(BASE+'/rooms').json()
        assert len(first['rooms']) == 50 and first['next_before']
        assert first['rooms'][0]['title'] == '图片与文件'
        assert first['rooms'][1]['title'] == '话题 53 说明'
        second = client.get(BASE+'/rooms', params={'before':first['next_before']}).json()
        assert len(second['rooms']) == 5 and second['next_before'] is None
        all_rooms = first['rooms'] + second['rooms']
        assert len({r['room'] for r in all_rooms}) == 55
        for cursor in ['0', '-1', str(2**63), 'bad']:
            assert client.get(BASE+'/rooms', params={'before':cursor}).status_code == 422


def test_new_room_does_not_interrupt_an_inflight_reply(app):
    calls = []
    async def respond(request):
        calls.append(json.loads(request.content))
        await asyncio.sleep(.2)
        return streamed('完成')
    app.state.settings.instant_openai_api_key = 'fixture-key'
    app.state.instant_chat.transport = httpx.MockTransport(respond)
    with TestClient(app) as client:
        headers = login(client)
        first = message('仍在执行')
        assert client.post(BASE+'/turns', headers=headers, json=first).status_code == 202
        listing = client.get(BASE+'/rooms').json()['rooms']
        assert listing[0]['running']
        second = {**message('独立任务', 'parallel-new-request'), 'room':'parallel-new-room'}
        assert client.post(BASE+'/turns', headers=headers, json=second).status_code == 202
        for request in [first, second]:
            assert wait_turn(client, request['request_key'])['state'] == 'done'
        assert len(calls) == 2
        assert all(not r['running'] for r in client.get(BASE+'/rooms').json()['rooms'])
