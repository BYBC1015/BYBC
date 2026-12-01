import asyncio
from urllib.parse import unquote

import anyio
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse

from .instant_chat import ChatError, InstantChat, identifier
from .instant_attachments import MAX_FILE_BYTES
from .mobile_routes import object_body


def register_instant_chat_routes(app):
    from .main import csrf_token, get_repo, require_api_device, require_user, verify_csrf_token

    chat = InstantChat(app.state.settings)
    app.state.instant_chat = chat
    upload_slot = asyncio.Semaphore(1)
    receive_slots = asyncio.Semaphore(4)
    app.router.add_event_handler('shutdown', chat.stop)

    def private(data, status=200):
        return JSONResponse(data, status_code=status, headers={'Cache-Control': 'private, no-store'})

    @app.exception_handler(ChatError)
    async def chat_error(request: Request, exc: ChatError):
        return private({'detail': str(exc)}, exc.status)

    async def mutation(request):
        require_user(request)
        verify_csrf_token(request, request.headers.get('x-csrf-token', ''))
        data = await object_body(request)
        return require_user(request), data

    async def read_upload(request):
        # Slow network bodies must not hold the image processing slot or block delivery of generated images.
        try:
            with anyio.fail_after(180):
                async with receive_slots:
                    raw=bytearray()
                    async for chunk in request.stream():
                        if len(raw)+len(chunk)>MAX_FILE_BYTES:
                            raise ChatError(413,'单个文件请控制在 20 MB 以内。')
                        raw.extend(chunk)
                    return bytes(raw)
        except TimeoutError:
            raise ChatError(408,'文件上传等待超时，草稿仍保留，请重试上传。') from None

    @app.post('/api/instant-chat/attachments/{key}')
    async def upload(request: Request, key: str):
        user = require_user(request)
        verify_csrf_token(request, request.headers.get('x-csrf-token', ''))
        identifier(key)
        name = unquote(request.headers.get('x-file-name', ''))
        raw = await read_upload(request)
        # Decode one image at a time; receive up to four bounded bodies independently.
        async with upload_slot:
            result = await anyio.to_thread.run_sync(chat.attachments.save, get_repo(request).connection,
                                                    user['id'], key, name, raw)
        return private({'attachment':result, 'viewer':user['id']})

    @app.get('/api/instant-chat/attachments/{key}')
    def attachment_receipt(request: Request, key: str):
        user = require_user(request)
        return private({'attachment':chat.attachments.receipt(get_repo(request).connection,user['id'],key),
                        'viewer':user['id']})

    @app.get('/api/instant-chat/attachments/{key}/content')
    def attachment_content(request: Request, key: str, download: bool = False):
        user = require_user(request)
        item = chat.attachments.get(get_repo(request).connection,user['id'],key)
        original = download or item['kind'] != 'image'
        path = chat.attachments.path(user['id'],key,original=original)
        if not path.is_file():
            raise ChatError(404, '附件文件暂时无法读取，请重新添加。')
        return FileResponse(path, media_type='application/octet-stream' if original else item['mime'],
                            filename=item['name'] if original else None,
                            headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/api/instant-chat')
    def get_chat(request: Request, room: str | None = None):
        user = require_user(request)
        if room is not None:
            identifier(room)
        repo = get_repo(request)
        return private({**chat.options(user,repo), **chat.transcript(repo, user, room),
                        'viewer':user['id'],'csrf':csrf_token(request)})

    @app.get('/api/instant-chat/preferences')
    def get_preferences(request: Request):
        user = require_user(request)
        return private({**chat.options(user,get_repo(request)), 'viewer':user['id'],'csrf':csrf_token(request)})

    @app.get('/api/instant-chat/rooms')
    def rooms(request: Request, before: int | None = None, known: str = ''):
        user=require_user(request)
        return private({**chat.rooms(get_repo(request),user,before,known.split(',') if known else []),'viewer':user['id']})

    @app.delete('/api/instant-chat/rooms/{room}')
    def delete_room(request: Request, room: str):
        user=require_user(request)
        verify_csrf_token(request,request.headers.get('x-csrf-token',''))
        return private({**chat.delete_room(get_repo(request),user,room),'viewer':user['id']})

    @app.put('/api/instant-chat/preferences')
    async def save_preferences(request: Request):
        user, data = await mutation(request)
        return private(chat.save_preferences(get_repo(request), user, data))

    @app.post('/api/instant-chat/turns')
    async def send(request: Request):
        user, data = await mutation(request)
        turn = chat.start(get_repo(request), user, data)
        return private({'turn': turn}, 202 if turn['state'] == 'running' else 200)

    @app.get('/api/instant-chat/turns/{key}')
    def status(request: Request, key: str):
        user = require_user(request)
        return private({'turn': chat.turn(get_repo(request), user['id'], identifier(key))})

    def trusted_device(request):
        device = require_api_device(request)
        if not chat.openai_device or chat.openai_device != device['id']:
            raise ChatError(403, '此设备未绑定即时聊天。')
        return device['id']

    @app.post('/api/instant-chat/device/claim')
    async def claim(request: Request):
        trusted_device(request)
        data = await object_body(request)
        repo, device_id = get_repo(request), trusted_device(request)
        capacity = data.get('capacity',True) is True
        image_tools = data.get('image_tools') is True
        chat.wake.clear()
        job = chat.device_claim(repo,device_id,capacity=capacity,image_tools=image_tools)
        if not job and data.get('wait') is True:
            try:
                await asyncio.wait_for(chat.wake.wait(),timeout=8)
            except asyncio.TimeoutError:
                pass
            job = chat.device_claim(repo,trusted_device(request),capacity=capacity,image_tools=image_tools)
        return private({'job':job})

    @app.post('/api/instant-chat/device/{turn_id}/update')
    async def update(request: Request, turn_id: int):
        trusted_device(request)
        data = await object_body(request, max_bytes=270 * 1024)
        accepted=chat.device_update(get_repo(request),trusted_device(request),turn_id,data)
        return private({'received':True,'accepted':accepted})

    @app.post('/api/instant-chat/device/{turn_id}/images/{key}')
    async def image_output(request: Request, turn_id: int, key: str):
        device_id=trusted_device(request)
        repo=get_repo(request)
        user_id=chat.output_owner(repo,device_id,turn_id,request.headers.get('x-chat-claim',''))
        identifier(key)
        raw=await read_upload(request)
        async with upload_slot:
            item=await anyio.to_thread.run_sync(chat.attachments.save_output,repo.connection,user_id,turn_id,key,raw)
        return private({'output':item})
