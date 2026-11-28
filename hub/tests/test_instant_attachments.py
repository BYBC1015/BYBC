import asyncio
import base64
import io
import json
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from test_instant_chat import BASE, message, streamed, wait_turn
from test_workspace_settings_api import login


def picture(size=(80, 40), color='red'):
    out = io.BytesIO()
    with Image.new('RGB', size, color) as image:
        image.save(out, format='PNG')
    return out.getvalue()


def upload(client, headers, raw=None, name='参考图.png', key='fixture-image-upload'):
    return client.post(BASE+'/attachments/'+key, content=picture() if raw is None else raw,
                       headers={**headers, 'x-file-name':quote(name), 'content-type':'application/octet-stream'})


def decoded_image(message_content):
    part = next(p for p in message_content if p['type'] in ('image_url','input_image'))
    url=part['image_url']['url'] if isinstance(part['image_url'],dict) else part['image_url']
    return Image.open(io.BytesIO(base64.b64decode(url.split(',', 1)[1])))


def test_image_only_upload_receipt_context_and_private_download(app, repo):
    calls = []
    def reply(request):
        calls.append(json.loads(request.content))
        return streamed('红色长方形')
    app.state.settings.instant_openai_api_key = 'fixture-only'
    app.state.instant_chat.transport = httpx.MockTransport(reply)
    with TestClient(app) as client:
        headers = login(client)
        raw = picture()
        saved = upload(client, headers, raw)
        assert saved.status_code == 200
        item = saved.json()['attachment']
        assert item['kind'] == 'image' and item['name'] == '参考图.png'
        assert '.private' not in saved.text and 'no-store' in saved.headers['cache-control']
        assert upload(client, headers, raw).json()['attachment'] == item
        assert upload(client, headers, picture(color='blue')).status_code == 409
        path = BASE+'/attachments/'+item['id']
        assert client.get(path+'/content?download=true').content == raw
        assert 'attachment;' in client.get(path+'/content?download=true').headers['content-disposition']
        preview = client.get(path+'/content')
        assert preview.headers['content-type'] == 'image/jpeg'
        assert preview.headers['x-content-type-options'] == 'nosniff'
        request = {**message(''), 'attachments':[item['id']]}
        accepted = client.post(BASE+'/turns', headers=headers, json=request)
        assert accepted.status_code == 202
        first = wait_turn(client, request['request_key'])
        assert first['attachments'] == [item] and first['state'] == 'done'
        assert client.post(BASE+'/turns',headers=headers,json=request).json()['turn'] == first
        assert client.post(BASE+'/turns',headers=headers,json={**request,'text':'different'}).status_code == 409
        assert client.post(BASE+'/turns',headers=headers,json={**request,'attachments':[],'text':'other'}).status_code == 409
        assert client.post(BASE+'/turns',headers=headers,json=message('它是什么颜色？','fixture-image-followup')).status_code == 202
        wait_turn(client,'fixture-image-followup')
        assert len(calls) == 2
        for call in calls:
            with decoded_image(call['input'][0]['content']) as image:
                assert image.size == (80,40)
                assert image.getpixel((20,20))[0] > 240
        assert client.get(BASE).json()['turns'][0]['attachments'] == [item]
        assert not repo.connection.execute('SELECT 1 FROM tasks').fetchone()
        assert not repo.connection.execute('SELECT 1 FROM entries').fetchone()


def test_attachment_auth_csrf_and_owner_isolation(app, repo):
    with TestClient(app) as client:
        assert upload(client, {}).status_code == 401
        headers = login(client)
        assert upload(client, {}).status_code == 403
        item = upload(client,headers).json()['attachment']
        repo.connection.execute("""INSERT INTO users(username,password_hash,role,created_at,updated_at)
            SELECT 'other',password_hash,'member',created_at,updated_at FROM users WHERE username='owner'""")
        repo.connection.commit()
        client.post('/login',data={'username':'other','password':'owner-password'})
        csrf = client.get(BASE).json()['csrf']
        for suffix in ['', '/content', '/content?download=true']:
            assert client.get(BASE+'/attachments/'+item['id']+suffix).status_code == 404
        assert client.post(BASE+'/turns',headers={'x-csrf-token':csrf},json={**message(), 'attachments':[item['id']]}).status_code == 404
        assert not repo.connection.execute('SELECT 1 FROM hub_instant_turns').fetchone()


@pytest.mark.parametrize('raw,name,status', [(b'bad','x.png',422),(b'','empty.txt',413),
    (b'\x00binary','data.txt',422),(b'%PDF-broken','broken.pdf',422),(b'bad','x.exe',422),
    (b'%PDF-1.4\n/Encrypt\n%%EOF','locked.pdf',422),('字'.encode()*32001,'long.txt',413)],
    ids=['corrupt-image','empty','binary','corrupt-pdf','unsupported','encrypted-pdf','long-text'])
def test_invalid_files_fail_before_a_paid_turn(app, repo, raw, name, status):
    with TestClient(app) as client:
        response = upload(client,login(client),raw,name)
        assert response.status_code == status
        assert not repo.connection.execute('SELECT 1 FROM hub_instant_attachments').fetchone()
        assert not repo.connection.execute('SELECT 1 FROM hub_instant_turns').fetchone()


def test_provider_capability_and_real_pdf_text_payloads(app):
    calls=[]
    def reply(request):
        calls.append(json.loads(request.content)); return streamed('ok',request.url.path.endswith('/responses'))
    app.state.instant_chat.transport=httpx.MockTransport(reply)
    with TestClient(app) as client:
        headers=login(client)
        for choice in ('gpt-6-astra','deepseek'):
            client.put(BASE+'/preferences',headers=headers,json={'choice':choice,'api_key':'fixture'})
        image=upload(client,headers).json()['attachment']
        pdf=upload(client,headers,b'%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF','brief.pdf','fixture-pdf-upload').json()['attachment']
        text=upload(client,headers,'目标：绿色背景'.encode('gb18030'),'brief.txt','fixture-text-upload').json()['attachment']
        for item in (image,pdf):
            response=client.post(BASE+'/turns',headers=headers,json={**message(choice='deepseek'),'attachments':[item['id']]})
            assert response.status_code==422 and 'GPT' in response.text
        assert not calls
        request={**message('阅读附件',choice='deepseek'),'attachments':[text['id']]}
        assert client.post(BASE+'/turns',headers=headers,json=request).status_code==202
        wait_turn(client,request['request_key'])
        assert '绿色背景' in calls[0]['messages'][0]['content']
        request={**message('阅读附件','fixture-pdf-question'),'attachments':[pdf['id']]}
        assert client.post(BASE+'/turns',headers=headers,json=request).status_code==202
        wait_turn(client,request['request_key'])
        part=calls[1]['input'][-1]['content'][1]
        assert part['type']=='input_file' and part['filename']=='brief.pdf'
        assert base64.b64decode(part['file_data'].split(',')[1]).startswith(b'%PDF-')


def test_attachment_validation_rolls_back_running_turn(app, repo):
    app.state.settings.instant_openai_api_key='fixture'
    with TestClient(app) as client:
        headers=login(client)
        item=upload(client,headers).json()['attachment']
        for ids in ([item['id']]*2, [item['id']]*5, [123], 'not-a-list', ['missing-upload-key']):
            assert client.post(BASE+'/turns',headers=headers,json={**message(),'attachments':ids}).status_code in (404,422)
        user=repo.connection.execute("SELECT id FROM users WHERE role='owner'").fetchone()
        app.state.instant_chat.attachments.path(user['id'],item['id']).unlink()
        assert client.post(BASE+'/turns',headers=headers,json={**message(),'attachments':[item['id']]}).status_code==422
        assert not repo.connection.execute('SELECT 1 FROM hub_instant_turns').fetchone()


def test_bound_worker_delivers_image_bytes_to_openai_once(app, repo):
    from codex_bridge.instant_chat_worker import handle
    device=repo.create_device('attachment-fixture')
    token=repo.create_api_token(device_id=device['id'],name='attachment fixture')
    device_headers={'authorization':'Bearer '+token.raw}
    app.state.instant_chat.openai_device=device['id']
    app.state.settings.instant_openai_api_key='fixture'
    calls=[]
    with TestClient(app) as client:
        headers=login(client)
        item=upload(client,headers).json()['attachment']
        client.post(BASE+'/device/claim',headers=device_headers,json={'image_tools':True})
        request={**message('看图'),'attachments':[item['id']]}
        assert client.post(BASE+'/turns',headers=headers,json=request).status_code==202
        job=client.post(BASE+'/device/claim',headers=device_headers,json={'image_tools':True}).json()['job']
        def feedback(request):
            response=client.post(request.url.path,headers=device_headers,json=json.loads(request.content))
            return httpx.Response(response.status_code,content=response.content)
        def provider(request):
            calls.append(json.loads(request.content))
            with decoded_image(calls[-1]['input'][-1]['content']) as image:
                assert image.size==(80,40)
            return streamed('红色')
        async def run():
            async with httpx.AsyncClient(base_url='https://hub.test/',transport=httpx.MockTransport(feedback)) as worker:
                await handle(worker,job,transport=httpx.MockTransport(provider))
        asyncio.run(run())
        assert wait_turn(client,request['request_key'])['answer']=='红色'
        assert client.post(BASE+'/turns',headers=headers,json=request).json()['turn']['state']=='done'
        assert len(calls)==1


def test_large_phone_photo_is_normalized_without_changing_original(app):
    out=io.BytesIO()
    with Image.new('L',(9000,5000),120) as image: image.save(out,format='PNG')
    raw=out.getvalue()
    with TestClient(app) as client:
        headers=login(client)
        response=upload(client,headers,raw)
        assert response.status_code==200
        path=BASE+'/attachments/'+response.json()['attachment']['id']+'/content'
        assert client.get(path+'?download=true').content==raw
        with Image.open(io.BytesIO(client.get(path).content)) as image:
            assert max(image.size)==2560
