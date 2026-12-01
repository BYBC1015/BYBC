import asyncio
import json

import httpx
import pytest

from codex_hub.instant_chat import InstantChat
from test_instant_chat import streamed
from test_instant_chat_browser import chat_server, live_hub, phone_connection, pw  # noqa: F401
from test_instant_attachments_browser import open_chat
from test_instant_attachments import picture


def current_room(page):
    return page.evaluate("""() => {
        const el=document.getElementById('ic-chat');
        return JSON.parse(sessionStorage.getItem('hub.instant.v1.'+el.dataset.user+'.'+el.dataset.api)).room;
    }""")


def choose_room(page, room):
    page.get_by_role('button', name='历史对话', exact=True).click()
    pw.expect(page.locator('#ic-history-status')).to_be_hidden()
    page.locator(f'.ic-room[data-room="{room}"]').click()


@pytest.mark.parametrize('width', [1440, 390, 320])
def test_new_room_drafts_files_history_and_reload(chat_server, width, tmp_path):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width':width, 'height':820})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            open_chat(page, base)
            if width == 1440:
                page.goto(base+'/projects?list=1')
                page.get_by_role('button', name='即时聊天', exact=True).click()
                pw.expect(page.locator('#ic-model')).to_be_enabled()
            page.locator('#ic-text').fill('第一段对话的记忆')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            old = current_room(page)
            page.locator('#ic-text').fill('保留在第一段的草稿')
            page.locator('#ic-files').set_input_files({'name':'草稿附件.png','mimeType':'image/png','buffer':picture()})
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            model = page.locator('#ic-model').inner_text()
            page.get_by_role('button', name='新建对话', exact=True).click()
            pw.expect(page.locator('#ic-text')).to_have_value('')
            pw.expect(page.locator('#ic-attachments')).to_be_hidden()
            pw.expect(page.locator('.ic-answer')).to_have_count(0)
            pw.expect(page.locator('#ic-model')).to_have_text(model)
            new = current_room(page)
            assert new != old
            page.reload()
            if width == 1440: page.get_by_role('button', name='即时聊天', exact=True).click()
            pw.expect(page.locator('#ic-model')).to_be_enabled()
            assert current_room(page) == new
            pw.expect(page.locator('.ic-answer')).to_have_count(0)
            page.locator('#ic-text').fill('第二段独立问题')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('四月')
            assert calls[1]['input'] == [{'role':'user','content':'第二段独立问题'}]
            choose_room(page, old)
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            pw.expect(page.locator('#ic-text')).to_have_value('保留在第一段的草稿')
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            choose_room(page, new)
            pw.expect(page.locator('.ic-answer')).to_have_text('四月')
            pw.expect(page.locator('#ic-text')).to_have_value('')
            assert len(calls) == 2
            assert page.locator('#ic-chat').evaluate('el=>el.scrollWidth<=el.clientWidth+1')
            for control in ['ic-new','ic-history-open','ic-text','ic-send']:
                assert page.locator('#'+control).evaluate('el=>{const r=el.getBoundingClientRect();return r.left>=0&&r.right<=innerWidth+1&&r.bottom<=innerHeight+1}')
            page.screenshot(path=str(tmp_path/f'new-room-{width}.png'))
            assert not errors
        finally: browser.close()


def test_switch_while_replying_recovers_result_without_replay(monkeypatch, request):
    calls = []
    original = InstantChat.__init__
    async def respond(upstream):
        calls.append(json.loads(upstream.content))
        await asyncio.sleep(1.5)
        return streamed('旧对话完成的结果')
    def setup(self, settings):
        original(self, settings, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(InstantChat, '__init__', setup)
    base = request.getfixturevalue('live_hub')
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            open_chat(page, base)
            page.locator('#ic-text').fill('等待结果')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-turn')).to_have_count(1)
            old = current_room(page)
            page.locator('#ic-new').click()
            pw.expect(page.locator('.ic-answer')).to_have_count(0)
            new = current_room(page)
            # Completion belongs to the original room even while another room is open.
            page.wait_for_function("""async () => {
                const data=await (await fetch('/api/instant-chat/rooms')).json();
                return data.rooms.length===1&&!data.rooms[0].running;
            }""")
            pw.expect(page.locator('.ic-answer')).to_have_count(0)
            assert current_room(page) == new
            choose_room(page, old)
            pw.expect(page.locator('.ic-answer')).to_have_text('旧对话完成的结果')
            assert len(calls) == 1
        finally: browser.close()


def test_late_old_transcript_and_offline_draft_do_not_enter_new_room(chat_server):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width':390,'height':820})
        held = []
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            open_chat(page, base)
            page.locator('#ic-text').fill('旧对话内容')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            old = current_room(page)
            page.route('**/api/instant-chat?room='+old, lambda route: held.append(route))
            page.locator('#ic-recover').evaluate('el=>el.click()')
            page.wait_for_timeout(100)
            assert held
            page.evaluate("""() => {
                const user=document.getElementById('ic-chat').dataset.user;
                sessionStorage.setItem('hub.phone./.scratch',JSON.stringify({user,text:'旧离线草稿',base:''}));
            }""")
            page.locator('#ic-text').fill('留在旧对话的草稿')
            page.locator('#ic-new').click()
            new = current_room(page)
            held.pop().fulfill(json={'room':old,'title':'旧对话','turns':[]})
            page.unroute('**/api/instant-chat?room='+old)
            pw.expect(page.locator('#ic-text')).to_have_value('')
            page.reload()
            pw.expect(page.locator('#ic-model')).to_be_enabled()
            assert current_room(page) == new
            pw.expect(page.locator('#ic-text')).to_have_value('')
            pw.expect(page.locator('#ic-offline-draft')).to_have_count(0)
            choose_room(page, old)
            pw.expect(page.locator('#ic-text')).to_have_value('留在旧对话的草稿')
            pw.expect(page.locator('#ic-offline-draft')).to_be_visible()
            assert len(calls) == 1 and not errors
        finally: browser.close()


def test_offline_draft_before_first_chat_response_is_recoverable(phone_connection):
    base, calls, disconnected = phone_connection
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        context = browser.new_context(**runner.devices['Pixel 7'])
        page = context.new_page()
        try:
            page.route('**/api/instant-chat', lambda route: route.abort('connectionreset'))
            page.goto(base+'/instant-chat')
            page.locator('[name=username]').fill('owner')
            page.locator('[name=password]').fill('owner-password')
            page.locator('button[type=submit]').click()
            pw.expect(page.locator('#ic-text')).to_be_visible()
            page.wait_for_function('navigator.serviceWorker.controller !== null')
            page.locator('#ic-text').fill('尚未联网也要保留的草稿')
            pw.expect(page.locator('#ic-new')).to_be_disabled()
            disconnected.set(); context.set_offline(True)
            page.reload()
            pw.expect(page.locator('#draft')).to_have_value('尚未联网也要保留的草稿')
            page.locator('#draft').fill('离线追加要求')
            page.unroute('**/api/instant-chat')
            disconnected.clear(); context.set_offline(False)
            pw.expect(page.locator('#ic-text')).to_have_value('离线追加要求', timeout=20000)
            pw.expect(page.locator('#ic-new')).to_be_enabled()
            assert not calls
        finally: browser.close()
