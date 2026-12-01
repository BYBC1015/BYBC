import json

import httpx
import pytest

from codex_hub.instant_chat import InstantChat
from test_instant_chat import streamed
from test_mobile_composer_browser import live_hub  # noqa: F401
from test_workspace_shell_browser import login_page
from test_workspace_product_ui_browser import VISUAL_VIEWPORT
from workspace_fixture import seed_workspace

pw = pytest.importorskip('playwright.sync_api')


@pytest.fixture
def chat_server(monkeypatch, request):
    calls = []
    original = InstantChat.__init__
    def respond(upstream):
        calls.append(json.loads(upstream.content))
        return streamed('已记住' if len(calls)==1 else '四月',upstream.url.path.endswith('/responses'))
    def setup(self, settings):
        original(self, settings, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(InstantChat, '__init__', setup)
    return request.getfixturevalue('live_hub'), calls


@pytest.mark.parametrize('width,homepage', [(1440,'/projects'), (390,'/projects?list=1')])
def test_open_chat_directly_and_switch_in_composer(chat_server, repo, width, homepage):
    base, calls = chat_server
    seed_workspace(repo, room_messages=1)
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width':width,'height':820})
        if width < 600: page.add_init_script(VISUAL_VIEWPORT)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            login_page(page,base)
            page.goto(base+homepage)
            entry = page.get_by_role('button', name='即时聊天', exact=True)
            expect = pw.expect
            expect(entry).to_be_visible()
            url = page.url
            for choice in ['deepseek','gpt-6.2-astra']:
                page.get_by_role('button',name='即时聊天预设',exact=True).click()
                expect(page.locator('#ic-save')).to_be_enabled()
                page.locator('#ic-default').select_option(choice)
                if choice != 'deepseek': page.locator('#ic-default-effort').select_option('max')
                page.locator('#ic-key').fill('fixture-only')
                page.locator('#ic-save').click()
                expect(page.locator('#ic-settings')).to_be_hidden()
            entry.click()
            expect(page.locator('#ic-text')).to_be_focused()
            expect(page.locator('#ic-picker')).to_be_hidden()
            expect(page.locator('#ic-model')).to_have_text('GPT-6.2 Astra Max ▾')
            if width < 600:
                page.evaluate('window.__setViewport({height:350,offsetTop:14})')
                assert page.locator('#ic-send').evaluate('el=>el.getBoundingClientRect().bottom<=364')
                page.evaluate('window.__setViewport({height:820,offsetTop:0})')
            page.locator('#ic-text').fill('记住四月')
            page.locator('#ic-send').click()
            expect(page.locator('.ic-answer')).to_have_text('已记住')
            page.locator('#ic-text').fill('刚才说的是哪个月？')
            page.locator('#ic-model').click()
            page.locator('#ic-choice [data-choice=deepseek]').click()
            expect(page.locator('#ic-picker')).to_be_hidden()
            expect(page.locator('#ic-text')).to_have_value('刚才说的是哪个月？')
            page.locator('#ic-send').click()
            expect(page.locator('.ic-answer').last).to_have_text('四月')
            assert len(calls)==2 and calls[1]['messages'][0]['content']=='记住四月'
            assert page.url==url
            assert page.locator('#ic-chat').evaluate('el => el.scrollWidth <= el.clientWidth+1 && el.getBoundingClientRect().right <= innerWidth+1')
            page.locator('#ic-text').fill('保留草稿')
            page.locator('#ic-close').click()
            page.reload()
            entry.click()
            expect(page.locator('#ic-text')).to_have_value('保留草稿')
            expect(page.locator('.ic-answer')).to_have_count(2)
            expect(page.locator('#ic-model')).to_have_text('DeepSeek V4 Pro ▾')
            assert page.request.get(base+'/api/instant-chat/preferences').json()['default_choice']=='gpt-6.2-astra'
            assert 'fixture-only' not in page.evaluate('JSON.stringify(sessionStorage)')
            assert not errors
        finally:
            browser.close()


def test_lost_send_response_recovers_without_second_model_call(chat_server, repo):
    base, calls = chat_server
    seed_workspace(repo, room_messages=1)
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            login_page(page,base)
            page.get_by_role('button', name='即时聊天预设', exact=True).click()
            pw.expect(page.locator('#ic-save')).to_be_enabled()
            page.locator('#ic-key').fill('fixture-only')
            page.locator('#ic-save').click()
            pw.expect(page.locator('#ic-settings')).to_be_hidden()
            page.get_by_role('button', name='即时聊天', exact=True).click()
            # A tab can remain open while another login rotates its session token.
            pw.expect(page.locator('#ic-model')).to_be_enabled()
            page.locator('#ic-chat').evaluate("el=>el.dataset.csrf='stale-token'")
            def lose_receipt(route):
                response=route.fetch()
                if response.status==403:
                    route.fulfill(response=response)
                    return
                assert response.status in (200,202)
                route.abort('connectionreset')
            page.route('**/api/instant-chat/turns', lose_receipt)
            page.locator('#ic-text').fill('重连时保留这句话')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            assert len(calls)==1
            pw.expect(page.locator('.ic-question')).to_have_count(1)
            pw.expect(page.locator('#ic-text')).to_have_value('')
        finally:
            browser.close()


def test_phone_starts_on_standalone_chat_and_returns_with_draft(chat_server, repo):
    base, calls = chat_server
    seed_workspace(repo, room_messages=1)
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        context = browser.new_context(**runner.devices['Pixel 7'])
        page = context.new_page()
        page.add_init_script(VISUAL_VIEWPORT)
        try:
            page.goto(base + '/')
            page.locator('[name=username]').fill('owner')
            page.locator('[name=password]').fill('owner-password')
            page.locator('button[type=submit]').click()
            pw.expect(page).to_have_url(base + '/instant-chat')
            pw.expect(page.locator('main[data-standalone]')).to_be_visible()
            assert page.locator('[data-ws-shell]').count() == 0
            page.get_by_role('button', name='预设', exact=True).click()
            pw.expect(page.locator('#ic-save')).to_be_enabled()
            page.locator('#ic-key').fill('fixture-only')
            page.locator('#ic-save').click()
            pw.expect(page.locator('#ic-settings')).to_be_hidden()
            page.locator('#ic-text').fill('记住四月')
            pw.expect(page.locator('#ic-text')).to_have_value('记住四月')
            pw.expect(page.locator('#ic-send'), page.locator('#ic-status').inner_text()).to_be_enabled()
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            page.locator('#ic-text').fill('我的草稿')
            page.evaluate('window.__setViewport({height:310,offsetTop:10})')
            assert page.locator('#ic-send').evaluate('el => el.getBoundingClientRect().bottom <= 320')
            page.get_by_role('link', name='项目', exact=True).click()
            pw.expect(page).to_have_url(base + '/projects?list=1')
            page.locator('.project-row').first.click()
            pw.expect(page.locator('[data-ws-shell]')).to_be_visible()
            page.get_by_role('link', name='即时聊天', exact=True).click()
            pw.expect(page.locator('#ic-text')).to_have_value('我的草稿')
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            page.goto(base + '/projects')
            pw.expect(page).to_have_url(base + '/instant-chat')
            assert len(calls) == 1
        finally:
            browser.close()


def test_mobile_project_bookmark_survives_login_and_plain_launch_goes_to_chat(app, repo):
    from fastapi.testclient import TestClient
    from urllib.parse import parse_qs, urlsplit

    data = seed_workspace(repo, room_messages=1)
    route = '/projects/workspace-team?conversation_id=' + str(data['conversation_id'])
    with TestClient(app, headers={'User-Agent':'iPhone Mobile'}, follow_redirects=False) as client:
        target = client.get(route).headers['location']
        return_to = parse_qs(urlsplit(target).query)['return_to'][0]
        assert return_to == route
        login = dict(username='owner',password='owner-password',return_to=return_to)
        assert client.post('/login',data=login).headers['location'] == route
        assert client.get('/').headers['location'] == '/instant-chat'
        assert client.get('/projects?list=1').status_code == 200
        assert client.get('/login?return_to=/downloads').headers['location'] == '/downloads'
        assert client.get('/',headers={'Sec-CH-UA-Mobile':'?0'}).headers['location'] == '/projects'


@pytest.mark.parametrize('device', [None, 'Pixel 7'])
def test_project_panel_survives_login_and_password_retry(chat_server, repo, device):
    base, _ = chat_server
    seed_workspace(repo, room_messages=1)
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch()
        context = browser.new_context(**(runner.devices[device] if device else {}))
        page = context.new_page()
        try:
            page.goto(base + '/projects/workspace-team?view=archive#members')
            page.locator('[name=username]').fill('owner')
            page.locator('[name=password]').fill('incorrect')
            page.locator('button[type=submit]').click()
            pw.expect(page.get_by_role('alert')).to_be_visible()
            page.locator('[name=username]').fill('owner')
            page.locator('[name=password]').fill('owner-password')
            page.locator('button[type=submit]').click()
            pw.expect(page).to_have_url(base + '/projects/workspace-team#settings=connections')
            pw.expect(page.locator('#ws-settings-tab-connections')).to_have_attribute('aria-selected', 'true')
        finally:
            browser.close()


@pytest.fixture
def phone_connection(chat_server):
    import http.client
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    upstream, calls = chat_server
    origin = urlsplit(upstream)
    disconnected = threading.Event()

    class MobileLink(BaseHTTPRequestHandler):
        def forward(self):
            if disconnected.is_set():
                self.close_connection = True
                return
            link = http.client.HTTPConnection(origin.hostname, origin.port, timeout=10)
            try:
                body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                link.request(self.command, self.path, body, dict(self.headers))
                reply = link.getresponse()
                data = reply.read()
                self.send_response(reply.status)
                for key, value in reply.getheaders():
                    if key.lower() not in {'connection','transfer-encoding','content-length','date','server'}:
                        self.send_header(key, value)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                link.close()

        do_GET = do_POST = forward
        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), MobileLink) as gateway:
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{gateway.server_port}', calls, disconnected
        finally:
            gateway.shutdown()
            thread.join(3)


@pytest.mark.parametrize('engine,device', [('chromium','Pixel 7'), ('webkit','iPhone 13')])
def test_offline_chat_draft_and_project_destination_recover_without_sending(phone_connection, repo, engine, device):
    from pathlib import Path
    base, calls, disconnected = phone_connection
    seed_workspace(repo, room_messages=1)
    with pw.sync_playwright() as runner:
        browser_type = getattr(runner, engine)
        if engine == 'webkit' and not Path(browser_type.executable_path).exists():
            pytest.skip('Playwright WebKit is not installed in this browser directory')
        browser = browser_type.launch()
        context = browser.new_context(**runner.devices[device])
        page = context.new_page()
        try:
            page.goto(base + '/instant-chat')
            page.locator('[name=username]').fill('owner')
            page.locator('[name=password]').fill('owner-password')
            page.locator('button[type=submit]').click()
            pw.expect(page.locator('#ic-model')).to_be_enabled()
            page.wait_for_function('navigator.serviceWorker.controller !== null')
            page.locator('#ic-text').fill('出门前写的草稿')
            disconnected.set()
            if engine == 'chromium':
                context.set_offline(True)
            page.reload()
            pw.expect(page.locator('#draft')).to_have_value('出门前写的草稿')
            page.locator('#draft').fill('地铁上补充的要求')
            page.goto(base + '/projects/workspace-team#files')
            pw.expect(page.get_by_role('heading')).to_have_text('项目资料')
            disconnected.clear()
            if engine == 'chromium':
                context.set_offline(False)
            pw.expect(page.locator('#ws-files')).to_be_visible(timeout=20000)
            pw.expect(page).to_have_url(base + '/projects/workspace-team#files')
            page.goto(base + '/instant-chat')
            pw.expect(page.locator('#ic-text')).to_have_value('地铁上补充的要求')
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            assert calls == []
            cached = page.evaluate("""async () => {
                const results = [];
                for (const key of await caches.keys()) for (const item of await (await caches.open(key)).keys()) results.push(new URL(item.url).pathname);
                return results;
            }""")
            assert cached == ['/static/phone-offline.html']
        finally:
            browser.close()


def test_wifi_login_response_recovers_in_place_without_sending(chat_server, repo):
    base, calls = chat_server
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch()
        context = browser.new_context(**runner.devices['Pixel 7'], service_workers='block')
        page = context.new_page()
        interrupted = []
        def network(route):
            if interrupted:
                route.continue_()
            else:
                interrupted.append(route.request.method)
                route.fulfill(status=401, content_type='text/html', body='<title>Wi-Fi login</title>')
        page.route('**/api/instant-chat', network)
        try:
            page.goto(base + '/instant-chat')
            page.locator('[name=username]').fill('owner')
            page.locator('[name=password]').fill('owner-password')
            page.locator('button[type=submit]').click()
            pw.expect(page.locator('#ic-text')).to_be_visible()
            page.locator('#ic-text').fill('边等边写')
            pw.expect(page.locator('#ic-model')).to_be_enabled(timeout=12000)
            pw.expect(page.locator('#ic-text')).to_have_value('边等边写')
            pw.expect(page.locator('#ic-status')).to_be_hidden()
            assert page.url == base + '/instant-chat'
            assert interrupted == ['GET'] and calls == []
        finally:
            browser.close()


def test_slow_chat_script_preserves_the_first_click_and_early_input(chat_server, repo):
    base, calls = chat_server
    seed_workspace(repo, room_messages=1)
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True)
        page = browser.new_page()
        held_scripts = []

        def delay_chat_script(route):
            if route.request.frame.url.split('?')[0].endswith('/instant-chat'):
                held_scripts.append(route)
            else:
                route.abort()

        try:
            login_page(page, base)
            page.route('**/static/instant-chat.js*', delay_chat_script)
            page.goto(base + '/projects?list=1')
            page.get_by_role('button', name='即时聊天', exact=True).click(no_wait_after=True)
            pw.expect(page.locator('main[data-standalone]')).to_be_visible()
            page.locator('#ic-text').fill('打开就开始写的草稿')
            assert len(held_scripts) == 1
            held_scripts[0].continue_()
            pw.expect(page.locator('#ic-model')).not_to_have_text('当前模型 ▾')
            pw.expect(page.locator('#ic-text')).to_have_value('打开就开始写的草稿')
            assert not calls
        finally:
            browser.close()
