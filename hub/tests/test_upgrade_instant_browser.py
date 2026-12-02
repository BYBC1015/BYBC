"""Free, local browser fault injection for the December instant-chat audit."""
import time

import pytest

from test_instant_chat_browser import chat_server, live_hub, pw  # noqa: F401
from test_instant_attachments_browser import open_chat
from test_instant_attachments import picture
from test_instant_rooms_browser import current_room, choose_room


def late_room(page, base, *, modal=False, hold=False, eligible=True):
    """Real local send with injected Hub receipt loss; model execution is mocked."""
    open_chat(page, base)
    if modal:
        page.goto(base+'/projects?list=1')
        page.locator('[data-ic-open]').first.click()
        pw.expect(page.locator('#ic-new')).to_be_enabled()
    page.evaluate("""() => {
        const timer=window.setTimeout, now=Date.now;
        window.__lateDelays=[]; window.__lateClockOffset=0;
        Date.now=()=>now()+window.__lateClockOffset;
        window.setTimeout=(fn,ms,...args)=>{
            if(ms===15000) { window.__lateDelays.push(ms); return timer(fn,100,...args); }
            return timer(fn,ms,...args);
        };
    }""")
    state = dict(old=None, final=None, checks=[], held=[], hold=hold, ready=False, second_running=False, second=None, unavailable=False)
    def submit(route):
        response = route.fetch()
        assert response.status in (200, 202)
        data = response.json()
        if state['old'] is None:
            state['old'] = {**data['turn'], 'state':'interrupted', 'answer':'已收到的部分',
                            'error':'上次连接中断，已保留收到的文字。',
                            'late_receipt_until':int((time.time()+600)*1000) if eligible else None}
            state['final'] = {**state['old'], 'state':'done', 'answer':'迟到的原任务结果',
                              'error':'', 'stage':'done', 'late_receipt_until':None}
            data['turn'] = state['old']
        elif state['second_running']:
            state['second'] = {**data['turn'], 'state':'running', 'answer':'', 'stage':'thinking', 'error':''}
            data['turn'] = state['second']
        route.fulfill(response=response, json=data)
    def status(route):
        key = route.request.url.rsplit('/', 1)[-1]
        if state['old'] and key == state['old']['request_key']:
            state['checks'].append(route.request.method)
            if state['hold']:
                state['held'].append(route)
            elif state['unavailable']:
                route.fulfill(status=503, json={'detail':'fixture receipt outage'})
            else:
                route.fulfill(json={'turn':state['final'] if state['ready'] else state['old']})
        elif state['second_running'] and state['second'] and key == state['second']['request_key']:
            route.fulfill(json={'turn':state['second']})
        else:
            route.continue_()
    def transcript(route):
        response = route.fetch()
        if not response.ok:
            route.fulfill(response=response)
            return
        data = response.json()
        if state['old']:
            data['turns'] = [(state['final'] if state['ready'] else state['old'])
                             if turn['request_key'] == state['old']['request_key'] else turn for turn in data['turns']]
        route.fulfill(response=response, json=data)
    page.route('**/api/instant-chat/turns', submit)
    page.route('**/api/instant-chat/turns/*', status)
    page.route('**/api/instant-chat?room=*', transcript)
    page.locator('#ic-text').fill('原任务')
    page.locator('#ic-send').click()
    pw.expect(page.locator('.ic-answer')).to_have_text('已收到的部分')
    return state


def wait_checks(page, state, count):
    until = time.monotonic()+6
    while len(state['checks']) < count and time.monotonic() < until:
        page.wait_for_timeout(25)
    assert len(state['checks']) >= count


@pytest.mark.parametrize('deleted', [False, True])
def test_visible_again_reconciles_remote_changes_without_resending(chat_server, deleted):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width':320, 'height':740})
        try:
            open_chat(page, base)
            room = current_room(page)
            page.locator('#ic-text').fill('本机未发送草稿')
            page.evaluate("""() => {
                window.__hidden = true;
                Object.defineProperty(document, 'hidden', {get:()=>window.__hidden});
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            headers = {'X-CSRF-Token':page.locator('#ic-chat').get_attribute('data-csrf')}
            if deleted:
                assert page.request.delete(base+'/api/instant-chat/rooms/'+room, headers=headers).ok
            else:
                response = page.request.post(base+'/api/instant-chat/turns', headers=headers, data={
                    'room':room, 'request_key':'remote-hidden-request', 'choice':'gpt-6-astra', 'text':'另一设备的消息'})
                assert response.status == 202
                page.wait_for_function("""async () => (await (await fetch('/api/instant-chat/turns/remote-hidden-request')).json()).turn.state==='done'""")
            page.evaluate("window.__hidden=false; document.dispatchEvent(new Event('visibilitychange'))")
            if deleted:
                page.wait_for_function("""old => {
                    const e=document.getElementById('ic-chat');
                    return JSON.parse(sessionStorage.getItem('hub.instant.v1.'+e.dataset.user+'.'+e.dataset.api)).room!==old;
                }""", arg=room)
                pw.expect(page.locator('#ic-text')).to_have_value('')
                assert not calls
            else:
                pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
                pw.expect(page.locator('#ic-text')).to_have_value('本机未发送草稿')
                assert len(calls) == 1
        finally:
            browser.close()


def test_changed_default_does_not_restore_an_obsolete_room_selection(chat_server):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            open_chat(page, base)
            old = current_room(page)
            page.locator('#ic-text').fill('保留草稿及房间')
            page.locator('#ic-model').click()
            page.locator('#ic-choice [data-choice=deepseek]').click()
            page.locator('#ic-new').click()
            page.get_by_role('button', name='预设', exact=True).click()
            pw.expect(page.locator('#ic-save')).to_be_enabled()
            page.locator('#ic-default').select_option('gpt-6.2-astra')
            page.locator('#ic-default-effort').select_option('max')
            page.locator('#ic-save').click()
            pw.expect(page.locator('#ic-settings')).to_be_hidden()
            pw.expect(page.locator('#ic-model')).to_have_text('GPT-6.2 Astra Max ▾')
            choose_room(page, old)
            pw.expect(page.locator('#ic-model')).to_have_text('GPT-6.2 Astra Max ▾')
            pw.expect(page.locator('#ic-text')).to_have_value('保留草稿及房间')
            assert not calls
        finally:
            browser.close()


def test_stale_attachment_failure_does_not_overwrite_newer_receipt(chat_server):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        held = []
        checks = []
        try:
            open_chat(page, base)
            page.locator('#ic-files').set_input_files({'name':'receipt.png', 'mimeType':'image/png', 'buffer':picture()})
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            def receipt(route):
                if route.request.method == 'GET' and not route.request.url.endswith('/content'):
                    checks.append(1)
                    if len(checks) == 1:
                        held.append(route)
                        return
                route.continue_()
            page.route('**/api/instant-chat/attachments/*', receipt)
            page.reload()
            pw.expect(page.locator('#ic-attachments')).to_contain_text('正在恢复附件')
            page.locator('#ic-recover').evaluate('el=>el.click()')
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            assert len(checks) == 2
            held.pop().fulfill(status=404, content_type='application/json', body='{"detail":"receipt not committed yet"}')
            page.wait_for_timeout(100)
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            assert not calls
        finally:
            browser.close()


def test_foreground_late_result_preserves_new_pending_reply_and_draft(chat_server):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            state = late_room(page, base)
            state['second_running'] = True
            page.locator('#ic-text').fill('新的问题')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_count(2)
            page.locator('#ic-text').fill('留给下一次的草稿')
            state['ready'] = True
            pw.expect(page.locator('.ic-answer').first).to_have_text('迟到的原任务结果')
            pw.expect(page.locator('.ic-answer').nth(1)).to_have_text('')
            pw.expect(page.locator('#ic-send')).to_be_disabled()
            pw.expect(page.locator('#ic-text')).to_have_value('留给下一次的草稿')
            checks = len(state['checks'])
            page.wait_for_timeout(350)
            assert len(state['checks']) == checks and checks > 0
            assert set(state['checks']) == {'GET'}
            assert set(page.evaluate('window.__lateDelays')) == {15000}
            state['second_running'] = False
            pw.expect(page.locator('.ic-answer').nth(1)).to_have_text('四月')
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            assert len(calls) == 2
        finally:
            browser.close()


def test_late_receipt_inflight_is_isolated_when_switching_rooms(chat_server):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            state = late_room(page, base, hold=True)
            old = current_room(page)
            wait_checks(page, state, 1)
            page.locator('#ic-new').click()
            page.locator('#ic-text').fill('新房间的草稿')
            state['ready'] = True
            state['held'].pop().fulfill(json={'turn':state['final']})
            page.wait_for_timeout(350)
            pw.expect(page.locator('.ic-answer')).to_have_count(0)
            pw.expect(page.locator('#ic-text')).to_have_value('新房间的草稿')
            assert len(state['checks']) == 1
            choose_room(page, old)
            pw.expect(page.locator('.ic-answer')).to_have_text('迟到的原任务结果')
            assert len(calls) == 1
        finally:
            browser.close()


@pytest.mark.parametrize('pause', ['hidden', 'closed'])
def test_late_receipt_stops_while_hidden_or_closed_and_discards_inflight(chat_server, pause):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            state = late_room(page, base, modal=pause=='closed', hold=True)
            wait_checks(page, state, 1)
            if pause == 'hidden':
                page.evaluate("""() => {
                    window.__hidden=true;
                    Object.defineProperty(document,'hidden',{get:()=>window.__hidden});
                    document.dispatchEvent(new Event('visibilitychange'));
                }""")
            else:
                page.locator('#ic-close').click()
            state['ready'] = True
            state['held'].pop().fulfill(json={'turn':state['final']})
            page.wait_for_timeout(350)
            assert len(state['checks']) == 1
            assert page.locator('.ic-answer').text_content() == '已收到的部分'
            if pause == 'hidden':
                page.evaluate("window.__hidden=false; document.dispatchEvent(new Event('visibilitychange'))")
            else:
                page.locator('[data-ic-open]').first.click()
            pw.expect(page.locator('.ic-answer')).to_have_text('迟到的原任务结果')
            assert len(calls) == 1
        finally:
            browser.close()


@pytest.mark.parametrize('bound', ['deadline', 'attempts', 'failures'])
def test_late_receipt_checks_expire_without_replaying_or_locking_composer(chat_server, bound):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            state = late_room(page, base)
            state['unavailable'] = bound == 'failures'
            wait_checks(page, state, 1 if bound=='deadline' else 20)
            if bound == 'deadline':
                page.evaluate('window.__lateClockOffset=600001')
            count = len(state['checks'])
            page.wait_for_timeout(350)
            assert len(state['checks']) == count <= 20
            page.locator('#ic-text').fill('到期后仍保留的草稿')
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            page.locator('#ic-recover').evaluate('el=>el.click()')
            page.wait_for_timeout(350)
            assert len(state['checks']) == count
            if bound != 'deadline':
                # Visiting another room cannot renew this request's exhausted budget.
                old = current_room(page)
                page.locator('#ic-new').click()
                choose_room(page, old)
                page.wait_for_timeout(350)
                assert len(state['checks']) == count
            pw.expect(page.locator('#ic-text')).to_have_value('到期后仍保留的草稿')
            assert len(calls) == 1
        finally:
            browser.close()


def test_model_stream_interruption_without_late_receipt_marker_is_not_polled(chat_server):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            state = late_room(page, base, eligible=False)
            page.wait_for_timeout(350)
            assert not state['checks'] and not page.evaluate('window.__lateDelays')
            assert len(calls) == 1
        finally:
            browser.close()
