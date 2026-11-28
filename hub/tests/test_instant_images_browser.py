import asyncio
import json

import httpx
import pytest

from codex_hub.instant_chat import InstantChat
from test_instant_chat_browser import live_hub, pw  # noqa: F401
from test_instant_attachments import picture
from test_instant_attachments_browser import open_chat
from test_instant_images import image_events


@pytest.fixture
def image_server(monkeypatch,request):
    calls=[]
    original=InstantChat.__init__
    class Stream(httpx.AsyncByteStream):
        def __init__(self,raw):self.raw=raw
        async def __aiter__(self):
            events=image_events(self.raw)
            yield ('data: '+json.dumps(events[0])+'\n\n').encode()
            await asyncio.sleep(.8)
            for event in events[1:]:yield ('data: '+json.dumps(event)+'\n\n').encode()
    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200,stream=Stream(picture(color='red' if len(calls)==1 else 'blue')))
    def setup(self,settings):original(self,settings,transport=httpx.MockTransport(respond))
    monkeypatch.setattr(InstantChat,'__init__',setup)
    return request.getfixturevalue('live_hub'),calls


@pytest.mark.parametrize('width',[1440,390])
def test_conversational_images_progress_edit_download_and_reload(image_server,width,tmp_path):
    base,calls=image_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page(viewport={'width':width,'height':820})
        errors=[];page.on('pageerror',lambda exc:errors.append(str(exc)))
        try:
            open_chat(page,base)
            if width==1440:
                page.goto(base+'/projects?list=1')
                page.get_by_role('button',name='即时聊天',exact=True).click()
                pw.expect(page.locator('#ic-model')).to_be_enabled()
            page.locator('#ic-text').fill('画一个红色长方形')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-message-note')).to_contain_text('正在生成或修改图片')
            pw.expect(page.locator('.ic-output-card img')).to_be_visible()
            pw.expect(page.locator('.ic-answer')).to_have_text('图片已完成。')
            assert len(calls)==1
            with page.expect_download() as transfer:
                page.get_by_role('link',name='下载原图',exact=True).click()
            target=tmp_path/'generated.png';transfer.value.save_as(target)
            assert target.read_bytes()==picture()
            page.get_by_role('button',name='继续修改',exact=True).click()
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            page.locator('#ic-text').fill('把它改成蓝色')
            def lose_receipt(route):
                response=route.fetch();assert response.status in (200,202)
                route.abort('connectionreset')
            page.route('**/api/instant-chat/turns',lose_receipt)
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-output-card img')).to_have_count(2)
            pw.expect(page.locator('.ic-answer').last).to_have_text('图片已完成。')
            assert len(calls)==2
            assert any(part['type']=='input_image' for part in calls[1]['input'][-1]['content'])
            page.reload()
            if width==1440:page.get_by_role('button',name='即时聊天',exact=True).click()
            pw.expect(page.locator('.ic-output-card img')).to_have_count(2)
            assert page.locator('#ic-chat').evaluate('el=>el.scrollWidth<=el.clientWidth+1')
            assert 'data:image' not in page.evaluate('JSON.stringify(sessionStorage)')
            assert not errors
        finally:browser.close()
