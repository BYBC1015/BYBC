import asyncio
import base64
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from codex_hub.instant_openai import PROTOCOL, response_updates
from codex_bridge.instant_chat_worker import handle
from codex_bridge.instant_delivery import Delivery, recover_deliveries
from test_instant_chat import BASE, message, streamed, wait_turn
from test_instant_attachments import picture
from test_workspace_settings_api import login


def image_events(raw=None, *, complete=True):
    raw=picture() if raw is None else raw
    item={'type':'image_generation_call','id':'ig_fixture','status':'completed','result':base64.b64encode(raw).decode()}
    events=[{'type':'response.image_generation_call.in_progress','item_id':'ig_fixture'},
            {'type':'response.output_item.done','item':item}]
    if complete:
        events.append({'type':'response.completed','response':{'status':'completed','output':[item,
            {'type':'message','content':[{'type':'output_text','text':'图片已完成。'}]}]}})
    return events


def image_stream(raw=None, **kwargs):
    return httpx.Response(200,text=''.join('data: '+json.dumps(event)+'\n\n' for event in image_events(raw,**kwargs)))


def test_generation_edit_context_original_download_and_idempotence(app,repo):
    calls=[];colors=['red','blue']
    def upstream(request):
        assert request.url.path=='/v1/responses'
        payload=json.loads(request.content);calls.append(payload)
        assert payload['tools'][0]['type']=='image_generation' and payload['tool_choice']=='auto'
        assert payload['store'] is False
        return image_stream(picture(color=colors[len(calls)-1]))
    app.state.settings.instant_openai_api_key='test-only'
    app.state.instant_chat.transport=httpx.MockTransport(upstream)
    with TestClient(app) as client:
        headers=login(client)
        first=message('画一个红色长方形')
        assert client.post(BASE+'/turns',headers=headers,json=first).status_code==202
        turn=wait_turn(client,first['request_key'])
        assert turn['state']=='done' and turn['stage']=='done' and len(turn['outputs'])==1
        image=turn['outputs'][0]
        assert client.get(BASE+'/attachments/'+image['id']+'/content?download=true').content==picture()
        assert client.post(BASE+'/turns',headers=headers,json=first).json()['turn']==turn
        assert len(calls)==1
        second=message('把它改成蓝色','fixture-edit-turn')
        client.post(BASE+'/turns',headers=headers,json=second)
        edited=wait_turn(client,second['request_key'])
        assert edited['state']=='done' and len(edited['outputs'])==1
        image_parts=[part for msg in calls[1]['input'] if isinstance(msg['content'],list)
                     for part in msg['content'] if part['type']=='input_image']
        assert len(image_parts)==1
        assert len(calls)==2
        assert repo.connection.execute('SELECT COUNT(*) FROM hub_instant_outputs').fetchone()[0]==2
        assert not repo.connection.execute('SELECT 1 FROM tasks').fetchone()
        assert not repo.connection.execute('SELECT 1 FROM entries').fetchone()


def test_generated_transparency_and_upload_reference(app):
    raw=io.BytesIO()
    with Image.new('RGBA',(64,64),(255,0,0,0)) as image:image.save(raw,format='PNG')
    app.state.settings.instant_openai_api_key='fixture'
    calls=[]
    def upstream(request):
        calls.append(json.loads(request.content));return image_stream(raw.getvalue())
    app.state.instant_chat.transport=httpx.MockTransport(upstream)
    with TestClient(app) as client:
        headers=login(client)
        request=message('画一个透明背景图')
        client.post(BASE+'/turns',headers=headers,json=request)
        original=wait_turn(client,request['request_key'])
        output=original['outputs'][0]
        preview=client.get(BASE+'/attachments/'+output['id']+'/content')
        assert preview.headers['content-type']=='image/png'
        with Image.open(io.BytesIO(preview.content)) as image:assert image.getpixel((1,1))[3]==0
        second={**message('修改这张图','fixture-transparent-edit'),'attachments':[output['id']]}
        client.post(BASE+'/turns',headers=headers,json=second)
        assert wait_turn(client,second['request_key'])['state']=='done'
        assert calls[1]['input'][-1]['content'][1]['image_url'].startswith('data:image/png;base64,')


@pytest.mark.parametrize('status,detail,expected',[(403,{'code':'organization_verification_required','message':'private-secret'},'验证'),
    (429,{'code':'insufficient_quota','message':'private-secret'},'额度'),
    (403,{'message':'private-secret'},'权限')])
def test_image_api_errors_are_safe_and_never_replayed(app,status,detail,expected):
    calls=[]
    def upstream(request):calls.append(1);return httpx.Response(status,json={'error':detail})
    app.state.settings.instant_openai_api_key='fixture'
    app.state.instant_chat.transport=httpx.MockTransport(upstream)
    with TestClient(app) as client:
        headers=login(client);request=message('生成一张图片')
        client.post(BASE+'/turns',headers=headers,json=request)
        turn=wait_turn(client,request['request_key'])
        assert turn['state']=='error' and expected in turn['error'] and 'private-secret' not in turn['error']
        assert not turn['outputs']
        assert client.post(BASE+'/turns',headers=headers,json=request).json()['turn']==turn
        assert len(calls)==1


def test_stream_disconnect_keeps_completed_image(app):
    app.state.settings.instant_openai_api_key='fixture'
    app.state.instant_chat.transport=httpx.MockTransport(lambda request:image_stream(complete=False))
    with TestClient(app) as client:
        headers=login(client);request=message('生成图')
        client.post(BASE+'/turns',headers=headers,json=request)
        turn=wait_turn(client,request['request_key'])
        assert turn['state']=='error' and len(turn['outputs'])==1
        assert '中断' in turn['error']


def test_worker_delivery_recovers_after_lost_receipts_without_regeneration(app,repo,tmp_path):
    device=repo.create_device('image-worker')
    token=repo.create_api_token(device_id=device['id'],name='fixture')
    device_headers={'authorization':'Bearer '+token.raw}
    app.state.instant_chat.openai_device=device['id'];app.state.settings.instant_openai_api_key='private-fixture-key'
    model_calls=[];outbox=tmp_path/'outbox';blocked=True
    with TestClient(app) as client:
        headers=login(client)
        # Old connectors cannot claim new image-capable turns or advertise readiness for them.
        client.post(BASE+'/device/claim',headers=device_headers,json={})
        assert client.post(BASE+'/turns',headers=headers,json=message()).status_code==424
        client.post(BASE+'/device/claim',headers=device_headers,json={'image_tools':True})
        client.post(BASE+'/turns',headers=headers,json=message('生成图片'))
        job=client.post(BASE+'/device/claim',headers=device_headers,json={'image_tools':True}).json()['job']
        assert job['protocol']==PROTOCOL
        def forward(request):
            if '/images/' in request.url.path:
                response=client.post(request.url.path,headers={**device_headers,'x-chat-claim':request.headers['x-chat-claim']},content=request.content)
                assert response.status_code==200
                if blocked:return httpx.Response(503)
            else:
                response=client.post(request.url.path,headers=device_headers,json=json.loads(request.content))
            return httpx.Response(response.status_code,content=response.content)
        def upstream(request):model_calls.append(1);return image_stream()
        async def execute():
            async with httpx.AsyncClient(base_url='https://hub.test/',transport=httpx.MockTransport(forward)) as worker:
                await handle(worker,job,transport=httpx.MockTransport(upstream),outbox=outbox)
        asyncio.run(execute())
        pending=list(outbox.glob('*/delivery.json'));assert len(pending)==1
        assert 'private-fixture-key' not in pending[0].read_text(encoding='utf-8')
        assert client.get(BASE+'/turns/test-request-one').json()['turn']['state']=='running'
        assert repo.connection.execute('SELECT COUNT(*) FROM hub_instant_outputs').fetchone()[0]==1
        blocked=False
        async def recover():
            async with httpx.AsyncClient(base_url='https://hub.test/',transport=httpx.MockTransport(forward)) as worker:
                await recover_deliveries(worker,outbox,set())
        asyncio.run(recover())
        turn=wait_turn(client,'test-request-one')
        assert turn['state']=='done' and len(turn['outputs'])==1 and len(model_calls)==1
        assert not list(outbox.glob('*/delivery.json'))
        wrong=client.post(BASE+'/device/'+str(job['turn_id'])+'/images/'+'f'*48,
            headers={**device_headers,'x-chat-claim':'x'*24},content=picture())
        assert wrong.status_code==404


def test_progress_heartbeat_during_silent_image_generation():
    class SlowImage(httpx.AsyncByteStream):
        async def __aiter__(self):
            events=image_events()
            yield ('data: '+json.dumps(events[0])+'\n\n').encode()
            await asyncio.sleep(.09)
            for event in events[1:]:yield ('data: '+json.dumps(event)+'\n\n').encode()
    async def run():
        payload={'model':'gpt-6.2-astra','messages':[{'role':'user','content':'生成图片'}],'max_completion_tokens':100}
        return [value async for value in response_updates('fixture',payload,2,heartbeat=.02,
            transport=httpx.MockTransport(lambda request:httpx.Response(200,stream=SlowImage())))]
    updates=asyncio.run(run())
    assert len([u for u in updates if u['stage']=='generating'])>=3
    assert sum(len(u['images']) for u in updates)==1 and updates[-1]['state']=='done'


def test_no_phantom_success_when_image_tool_returns_no_image(app):
    events=[{'type':'response.image_generation_call.in_progress'},
            {'type':'response.completed','response':{'status':'completed','output':[]}}]
    app.state.settings.instant_openai_api_key='fixture'
    app.state.instant_chat.transport=httpx.MockTransport(lambda request:httpx.Response(200,
        text=''.join('data: '+json.dumps(event)+'\n\n' for event in events)))
    with TestClient(app) as client:
        client.post(BASE+'/turns',headers=login(client),json=message('生图'))
        turn=wait_turn(client,'test-request-one')
        assert turn['state']=='error' and not turn['outputs'] and '未生成完成' in turn['error']
