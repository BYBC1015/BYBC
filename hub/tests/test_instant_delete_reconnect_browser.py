import pytest

from test_instant_chat_browser import chat_server, live_hub, pw  # noqa: F401
from test_instant_attachments_browser import open_chat
from test_instant_rooms_browser import current_room, choose_room


@pytest.mark.parametrize('width',[1440,390,320])
def test_delete_history_active_drafts_reload_and_other_tabs(chat_server,width):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        context=browser.new_context(viewport={'width':width,'height':820})
        page=context.new_page();errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        try:
            open_chat(page,base)
            page.locator('#ic-text').fill('准备删除的对话')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            old=current_room(page)
            # A second tab has its own session cache of the same conversation.
            second=context.new_page();second.goto(base+'/instant-chat')
            pw.expect(second.locator('.ic-answer')).to_have_text('已记住')
            page.locator('#ic-text').fill('不应复活的旧草稿')
            page.locator('#ic-new').click()
            fresh=current_room(page)
            page.locator('#ic-text').fill('新的草稿保留')
            page.locator('#ic-history-open').click()
            pw.expect(page.locator('#ic-history-status')).to_be_hidden()
            page.get_by_role('button',name='删除对话：准备删除的对话',exact=True).click()
            page.get_by_role('button',name='取消',exact=True).click()
            assert page.locator('.ic-room[data-room="'+old+'"]').count()==1
            page.get_by_role('button',name='删除对话：准备删除的对话',exact=True).click()
            page.get_by_role('button',name='确认删除',exact=True).click()
            pw.expect(page.locator('.ic-room[data-room="'+old+'"]')).to_have_count(0)
            pw.expect(second.locator('.ic-answer')).to_have_count(0)
            assert current_room(second)!=old
            page.locator('#ic-history-close').click()
            assert current_room(page)==fresh
            pw.expect(page.locator('#ic-text')).to_have_value('新的草稿保留')
            page.reload();pw.expect(page.locator('#ic-model')).to_be_enabled()
            page.locator('#ic-history-open').click()
            pw.expect(page.locator('#ic-history-status')).to_be_hidden()
            assert page.locator('.ic-room[data-room="'+old+'"]').count()==0
            page.get_by_role('button',name='删除对话：新的草稿保留',exact=True).click()
            page.get_by_role('button',name='确认删除',exact=True).click()
            pw.expect(page.locator('#ic-history')).to_be_hidden()
            pw.expect(page.locator('#ic-text')).to_have_value('')
            assert current_room(page)!=fresh and len(calls)==1 and not errors
        finally:browser.close()


def test_lost_delete_receipt_and_remote_cache_reconciliation(chat_server):
    base,_=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page()
        try:
            open_chat(page,base)
            page.locator('#ic-text').fill('待删草稿')
            old=current_room(page)
            page.locator('#ic-new').click()
            def lose_delete(route):
                if route.request.method!='DELETE':return route.continue_()
                assert route.fetch().status==200
                route.abort('connectionreset')
            page.route('**/api/instant-chat/rooms/*',lose_delete)
            page.locator('#ic-history-open').click()
            pw.expect(page.locator('#ic-history-status')).to_be_hidden()
            page.get_by_role('button',name='删除对话：待删草稿',exact=True).click()
            page.get_by_role('button',name='确认删除',exact=True).click()
            pw.expect(page.locator('#ic-history-status')).to_have_text('对话已删除。')
            assert not page.locator('.ic-room[data-room="'+old+'"]').count()
            page.locator('#ic-history-close').click()
            # Simulate an older cache on another device, without a storage notification.
            page.evaluate("""old=>{
                const el=document.getElementById('ic-chat'),key='hub.instant.v1.'+el.dataset.user+'.'+el.dataset.api;
                const m=JSON.parse(sessionStorage.getItem(key));m.rooms[old]={draft:'过时草稿',count:1,updated:Date.now()};
                sessionStorage.setItem(key,JSON.stringify(m));
            }""",old)
            # Reload uses an init script because pagehide legitimately saves the active state.
            page.add_init_script("""(()=>{const keys=Object.keys(sessionStorage).filter(k=>k.startsWith('hub.instant.v1.')&&!k.endsWith('.deleted'));
                for(const key of keys){const m=JSON.parse(sessionStorage.getItem(key));m.rooms[OLD]={draft:'过时草稿',count:1,updated:Date.now()};sessionStorage.setItem(key,JSON.stringify(m));}})();""".replace('OLD',repr(old)))
            page.reload();pw.expect(page.locator('#ic-model')).to_be_enabled()
            page.locator('#ic-history-open').click()
            pw.expect(page.locator('#ic-history-status')).to_have_text('还没有历史对话。')
            assert not page.locator('.ic-room[data-room="'+old+'"]').count()
        finally:browser.close()


def test_transient_history_and_read_timeout_recover_without_navigation(chat_server):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page();errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        held=[];requests=[];history_failures=[]
        try:
            open_chat(page,base)
            page.locator('#ic-text').fill('慢网络草稿')
            # Accelerate only the read deadline, so the real abort and retry paths run.
            page.evaluate('''() => {const timer=window.setTimeout;
                window.setTimeout=(fn,ms,...args)=>timer(fn,ms===25000?300:ms,...args);}''')
            def delayed(route):
                requests.append(route.request.url)
                if len(requests)==1:held.append(route)
                else:route.continue_()
            page.route('**/api/instant-chat?room=*',delayed)
            page.locator('#ic-recover').evaluate('el=>el.click()')
            page.wait_for_function("document.getElementById('ic-send').disabled===false")
            pw.expect(page.locator('#ic-text')).to_have_value('慢网络草稿')
            # Wait until the bounded read retry has actually happened.
            page.wait_for_timeout(1400)
            assert len(requests)>=2
            held.pop().abort()
            page.unroute('**/api/instant-chat?room=*')
            def unavailable(route):
                history_failures.append(1)
                if len(history_failures)<=2:route.fulfill(status=503,content_type='text/html',body='gateway unavailable')
                else:route.continue_()
            page.route('**/api/instant-chat/rooms*',unavailable)
            page.locator('#ic-history-open').click()
            pw.expect(page.locator('#ic-history-status')).to_be_hidden(timeout=12000)
            pw.expect(page.locator('.ic-room')).to_contain_text('慢网络草稿')
            assert len(history_failures)>=3 and page.url==base+'/instant-chat' and not calls and not errors
        finally:browser.close()


def test_deleted_room_reload_is_blank_and_does_not_replay_pending(chat_server):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page()
        try:
            open_chat(page,base)
            old=current_room(page)
            csrf=page.locator('#ic-chat').get_attribute('data-csrf')
            assert page.request.delete(base+'/api/instant-chat/rooms/'+old,headers={'X-CSRF-Token':csrf}).status==200
            page.reload()
            pw.expect(page.locator('#ic-model')).to_be_enabled()
            page.wait_for_function("""old=>{const el=document.getElementById('ic-chat');return JSON.parse(sessionStorage.getItem('hub.instant.v1.'+el.dataset.user+'.'+el.dataset.api)).room!==old;}""",arg=old)
            pw.expect(page.locator('#ic-turns')).to_be_empty()
            assert not calls
        finally:browser.close()


def test_gateway_timeout_after_submit_recovers_receipt_without_second_model_call(chat_server):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page()
        try:
            open_chat(page,base)
            def timeout_after_accepting(route):
                response=route.fetch()
                assert response.status==202
                route.fulfill(status=408,content_type='application/json',body='{"detail":"gateway timeout"}')
            page.route('**/api/instant-chat/turns',timeout_after_accepting)
            page.locator('#ic-text').fill('网络超时也不要重复调用')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            pw.expect(page.locator('#ic-text')).to_have_value('')
            assert len(calls)==1
        finally:browser.close()


def test_conflicting_submit_refreshes_server_conversation_and_keeps_unsent_draft(chat_server):
    base,_=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page()
        try:
            open_chat(page,base)
            room=current_room(page)
            csrf=page.locator('#ic-chat').get_attribute('data-csrf')
            response=page.request.post(base+'/api/instant-chat/turns',headers={'X-CSRF-Token':csrf},data={
                'room':room,'request_key':'other-device-message','choice':'gpt-6-astra','text':'其他设备刚发来的消息'})
            assert response.status==202
            page.route('**/api/instant-chat/turns',lambda route:route.fulfill(status=409,content_type='application/json',body='{"detail":"另一条消息正在回复"}'))
            page.locator('#ic-text').fill('我的新草稿')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-question')).to_have_text('其他设备刚发来的消息')
            pw.expect(page.locator('#ic-text')).to_have_value('我的新草稿')
        finally:browser.close()
