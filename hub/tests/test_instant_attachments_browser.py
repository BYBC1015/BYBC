import base64

import pytest

from test_instant_chat_browser import chat_server, live_hub, pw  # noqa: F401
from test_instant_attachments import picture, decoded_image
from test_workspace_product_ui_browser import VISUAL_VIEWPORT


def open_chat(page, base):
    page.goto(base+'/instant-chat')
    page.locator('[name=username]').fill('owner')
    page.locator('[name=password]').fill('owner-password')
    page.locator('button[type=submit]').click()
    pw.expect(page.locator('#ic-model')).to_be_enabled()
    page.get_by_role('button',name='预设',exact=True).click()
    pw.expect(page.locator('#ic-save')).to_be_enabled()
    page.locator('#ic-key').fill('fixture-only')
    page.locator('#ic-save').click()
    pw.expect(page.locator('#ic-settings')).to_be_hidden()


@pytest.mark.parametrize('width',[1440,390])
def test_picker_preview_reload_image_only_and_download(chat_server,width,tmp_path):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page(viewport={'width':width,'height':820})
        if width==390: page.add_init_script(VISUAL_VIEWPORT)
        errors=[]; page.on('pageerror',lambda exc:errors.append(str(exc)))
        try:
            open_chat(page,base)
            with page.expect_file_chooser() as chosen:
                page.get_by_role('button',name='添加图片或文件').click()
            chosen.value.set_files({'name':'参考图.png','mimeType':'image/png','buffer':picture()})
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            pw.expect(page.locator('#ic-attachments img')).to_be_visible()
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            page.reload()
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            pw.expect(page.locator('#ic-text')).to_have_value('')
            if width==390:
                page.evaluate('window.__setViewport({height:360,offsetTop:10})')
                assert page.locator('#ic-send').evaluate('el=>el.getBoundingClientRect().bottom<=370')
                assert page.locator('#ic-attachments').evaluate('el=>el.getBoundingClientRect().top>=0')
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            pw.expect(page.locator('#ic-attachments')).to_be_hidden()
            pw.expect(page.locator('.ic-turn-files img')).to_be_visible()
            assert len(calls)==1
            with decoded_image(calls[0]['messages'][0]['content']) as image: assert image.size==(80,40)
            with page.expect_download() as downloaded:
                page.get_by_role('link',name='参考图.png · 下载').click()
            target=tmp_path/'download.png'; downloaded.value.save_as(target)
            assert target.read_bytes()==picture()
            assert page.url==base+'/instant-chat'
            page.reload()
            pw.expect(page.locator('.ic-turn-files img')).to_be_visible()
            assert not errors
        finally: browser.close()


def test_paste_drop_remove_and_lost_receipts(chat_server):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page()
        try:
            open_chat(page,base)
            page.locator('#ic-chat').evaluate("el=>el.dataset.csrf='expired'")
            def lose_upload_receipt(route):
                if route.request.method!='POST': return route.continue_()
                response=route.fetch()
                if response.status==403: return route.fulfill(response=response)
                assert response.status==200
                route.abort('connectionreset')
            page.route('**/api/instant-chat/attachments/*',lose_upload_receipt)
            raw=base64.b64encode(picture()).decode()
            page.locator('#ic-text').evaluate('''(el, raw) => {
                const data=new DataTransfer();
                data.items.add(new File([Uint8Array.from(atob(raw),c=>c.charCodeAt(0))],'粘贴.png',{type:'image/png'}));
                el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}));
            }''',raw)
            pw.expect(page.locator('#ic-attachments')).to_contain_text('已添加')
            page.locator('#ic-chat').evaluate('''(el, raw) => {
                const data=new DataTransfer();
                data.items.add(new File([Uint8Array.from(atob(raw),c=>c.charCodeAt(0))],'拖入.png',{type:'image/png'}));
                el.dispatchEvent(new DragEvent('drop',{dataTransfer:data,bubbles:true,cancelable:true}));
            }''',raw)
            pw.expect(page.locator('.ic-attachment')).to_have_count(2)
            pw.expect(page.locator('.ic-attachment').nth(1)).to_contain_text('已添加')
            page.get_by_role('button',name='移除 拖入.png').click()
            pw.expect(page.locator('.ic-attachment')).to_have_count(1)
            def lose_message_receipt(route):
                response=route.fetch(); assert response.status in (200,202)
                route.abort('connectionreset')
            page.route('**/api/instant-chat/turns',lose_message_receipt)
            page.locator('#ic-send').click()
            pw.expect(page.locator('.ic-answer')).to_have_text('已记住')
            pw.expect(page.locator('#ic-attachments')).to_be_hidden()
            assert len(calls)==1
            assert len([p for p in calls[0]['messages'][0]['content'] if p['type']=='image_url'])==1
        finally: browser.close()


def test_failed_upload_preserves_text_and_retries_same_identity(chat_server):
    base,calls=chat_server
    with pw.sync_playwright() as runner:
        browser=runner.chromium.launch(headless=True)
        page=browser.new_page()
        try:
            open_chat(page,base)
            page.locator('#ic-text').fill('请查看这张图')
            attempted=[]
            def interrupt(route):
                if route.request.method=='POST': attempted.append(route.request.url); route.abort('connectionreset')
                else: route.continue_()
            page.route('**/api/instant-chat/attachments/*',interrupt)
            page.locator('#ic-files').set_input_files({'name':'retry.png','mimeType':'image/png','buffer':picture()})
            pw.expect(page.get_by_role('button',name='重试上传')).to_be_visible()
            pw.expect(page.locator('#ic-send')).to_be_disabled()
            pw.expect(page.locator('#ic-text')).to_have_value('请查看这张图')
            page.unroute('**/api/instant-chat/attachments/*',interrupt)
            with page.expect_request(lambda req: '/attachments/' in req.url and req.method=='POST') as retry:
                page.get_by_role('button',name='重试上传').click()
            assert retry.value.url==attempted[0]
            pw.expect(page.locator('#ic-send')).to_be_enabled()
            assert not calls
        finally: browser.close()
