import asyncio
import json
import threading

import httpx
import pytest

from codex_hub.instant_chat import InstantChat
from test_instant_chat import streamed
from test_instant_chat_browser import chat_server, live_hub, pw  # noqa: F401
from test_instant_attachments_browser import open_chat
from test_instant_attachments import picture
from test_instant_rooms_browser import current_room, choose_room


@pytest.mark.parametrize('width',[1440,390,320])
def test_two_rooms_send_during_slow_receipt_disconnect_and_recover(monkeypatch,request,width):
    calls=[];release=threading.Event();original=InstantChat.__init__
    async def upstream(request):
        payload=json.loads(request.content);calls.append(payload)
        question=payload['input'][0]['content']
        if question=='慢对话':
            while not release.is_set():await asyncio.sleep(.02)
        return streamed(question+'完成')
    def setup(self,settings):original(self,settings,transport=httpx.MockTransport(upstream))
    monkeypatch.setattr(InstantChat,'__init__',setup)
    base=request.getfixturevalue('live_hub')
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page(viewport={'width':width,'height':820});held=[];errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        try:
            open_chat(page,base)
            if width==1440:
                page.goto(base+'/projects?list=1');page.locator('[data-ic-open]').first.click()
                pw.expect(page.locator('#ic-new')).to_be_enabled()
            def receipt(route):
                if route.request.post_data_json['text']=='慢对话':held.append((route,route.fetch()))
                else:route.continue_()
            page.route('**/api/instant-chat/turns',receipt)
            page.locator('#ic-text').fill('慢对话');page.locator('#ic-send').click()
            page.wait_for_timeout(100);assert held
            old=current_room(page)
            # The original POST is still waiting, independently of the provider's thinking time.
            pw.expect(page.locator('#ic-new')).to_be_enabled()
            page.locator('#ic-new').click()
            pw.expect(page.locator('#ic-text')).to_have_value('')
            page.locator('#ic-text').fill('快对话');page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('快对话完成')
            fresh=current_room(page)
            page.locator('#ic-text').fill('快对话后续草稿')
            # Only the old receipt connection breaks; no model request is replayed.
            held.pop()[0].abort('connectionreset')
            release.set()
            page.wait_for_timeout(250)
            assert current_room(page)==fresh
            pw.expect(page.locator('#ic-text')).to_have_value('快对话后续草稿')
            pw.expect(page.locator('.ic-answer')).to_have_text('快对话完成')
            choose_room(page,old)
            pw.expect(page.locator('.ic-answer')).to_have_text('慢对话完成')
            pw.expect(page.locator('#ic-text')).to_have_value('')
            page.locator('#ic-text').fill('慢对话下一条草稿')
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            choose_room(page,fresh)
            pw.expect(page.locator('#ic-text')).to_have_value('快对话后续草稿')
            assert len(calls)==2 and not errors
        finally:
            release.set();browser.close()


def test_return_before_post_receipt_and_late_upload_keep_own_room(chat_server):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True);page=browser.new_page();held=[]
        try:
            open_chat(page,base)
            page.route('**/api/instant-chat/attachments/*',lambda route:held.append(route) if route.request.method=='POST' else route.continue_())
            page.locator('#ic-text').fill('附件所在的草稿')
            old=current_room(page)
            page.locator('#ic-files').set_input_files({'name':'旧对话.png','mimeType':'image/png','buffer':picture()})
            pw.expect(page.locator('#ic-attachments')).to_contain_text('正在上传')
            page.locator('#ic-new').click()
            pw.expect(page.locator('#ic-attachments')).to_be_hidden()
            page.locator('#ic-text').fill('第二段的问题')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            fresh=current_room(page)
            assert held
            held.pop().continue_()
            page.wait_for_timeout(200)
            pw.expect(page.locator('#ic-attachments')).to_be_hidden()
            choose_room(page,old)
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            pw.expect(page.locator('#ic-text')).to_have_value('附件所在的草稿')
            def post(route):held.append((route,route.fetch()))
            page.route('**/api/instant-chat/turns',post)
            page.locator('#ic-send').click()
            page.wait_for_timeout(100);assert held
            choose_room(page,fresh)
            choose_room(page,old)
            pw.expect(page.locator('.ic-answer')).to_have_text('四月')
            page.locator('#ic-text').fill('返回后写的草稿')
            route,response=held.pop();route.fulfill(response=response)
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            pw.expect(page.locator('#ic-text')).to_have_value('返回后写的草稿')
            pw.expect(page.locator('#ic-attachments')).to_be_hidden()
            assert len(calls)==2
        finally:browser.close()
