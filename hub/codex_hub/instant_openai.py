"""Responses streaming for conversational image generation; never replay model POSTs."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from contextlib import asynccontextmanager

import anyio
import httpx

from .instant_chat import ChatError, MAX_ANSWER

PROTOCOL = 'responses-images-v1'
IMAGE_MODEL = 'gpt-image-2.5-sunburst'
IMAGE_TIMEOUT = 600
STAGES = {'thinking', 'generating', 'saving', 'replying', 'done'}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
INSTRUCTIONS = (
    '你是 Hub 即时聊天助手。用户要求生成、绘制、制作或修改图片时，直接使用 image_generation 工具完成，'
    '不要仅返回提示词或声称不能生成。用户只要求识图、解释、咨询或讨论能力时，不要调用图片工具。'
    '修改图片时使用用户本轮上传的图片，或上下文里最近交付的图片；缺少所指图片时说明需要哪张图，不编造参考图。'
    '默认每次生成一张，只有用户明确要求多张才生成多张，每条最多四张。'
    '保留用户要求不变的细节。图片工具的真实结果会由 Hub 自动展示并提供下载，不要编造链接或本机文件路径。'
    '只有工具实际返回图片才说已完成，工具失败就如实说明。普通对话保持简洁并沿用用户的语言。'
)


def response_payload(payload):
    messages=[]
    for message in payload['messages']:
        content=message['content']
        if isinstance(content,list):
            converted=[]
            for part in content:
                if part['type']=='text':
                    converted.append({'type':'input_text','text':part['text']})
                elif part['type']=='image_url':
                    converted.append({'type':'input_image','image_url':part['image_url']['url'],'detail':'auto'})
                elif part['type']=='file':
                    converted.append({'type':'input_file',**part['file']})
            content=converted
        messages.append({'role':message['role'],'content':content})
    return dict(model=payload['model'],input=messages,stream=True,store=False,
                reasoning={'effort':payload.get('reasoning_effort','medium')},
                max_output_tokens=payload['max_completion_tokens'],instructions=INSTRUCTIONS,
                tools=[dict(type='image_generation',model=IMAGE_MODEL,action='auto',output_format='png',quality='auto')],
                tool_choice='auto',max_tool_calls=4)


def safe_error(status, detail=None):
    detail=detail if isinstance(detail,dict) else {}
    code=str(detail.get('code') or '').lower()
    message=str(detail.get('message') or '').lower()
    if 'verif' in code or ('organization' in message and 'verif' in message):
        return '此 API 账户尚未完成图片模型所需的组织验证，请在 OpenAI 平台完成验证后重试。'
    if status in (402,429) or code in ('insufficient_quota','rate_limit_exceeded'):
        return 'API 额度不足或请求过于频繁，请检查额度或稍后再试；不会自动重复生成。'
    if 'content_policy' in code or 'moderation' in code:
        return '图片服务未接受本次内容，请调整描述后再试。'
    return {400:'模型未能接收本次请求，请检查描述或附件。',401:'API 密钥无效，请更新聊天预设。',
            403:'此 API 密钥没有所选模型或图片工具的使用权限。',404:'此 API 无法使用所选模型或图片工具。'
            }.get(status,'模型服务未完成这次回复，已保留收到的内容；不会自动重新生成。')


@asynccontextmanager
async def _connected_response(client,key,payload):
    # Retry only failed TCP/TLS establishment, before a response stream exists.
    # Never retry read timeouts, a closed stream, HTTP errors or an ambiguous POST.
    for attempt in range(3):
        stream=client.stream('POST','https://api.openai.com/v1/responses',json=response_payload(payload),
                             headers={'Authorization':'Bearer '+key})
        try:
            response=await stream.__aenter__()
        except (httpx.ConnectError,httpx.ConnectTimeout):
            if attempt==2:raise
            await asyncio.sleep(attempt+1)
            continue
        try:
            yield response
        finally:
            await stream.__aexit__(None,None,None)
        return


async def _events(key,payload,timeout,transport,use_system_network):
    async with httpx.AsyncClient(transport=transport,follow_redirects=False,trust_env=use_system_network,
                                 timeout=httpx.Timeout(timeout,connect=15)) as client:
        async with _connected_response(client,key,payload) as response:
            if response.status_code!=200:
                detail={}
                try:
                    body=json.loads(await response.aread());detail=body.get('error',{})
                except (ValueError,AttributeError):
                    pass
                raise ChatError(response.status_code,safe_error(response.status_code,detail))
            async for line in response.aiter_lines():
                if len(line)>32*1024*1024:
                    raise ChatError(502,'模型返回的单张图片过大，已停止接收。')
                if not line.startswith('data:'): continue
                raw=line[5:].strip()
                if raw=='[DONE]': return
                event=json.loads(raw)
                if not isinstance(event,dict): raise ChatError(502,'模型响应格式异常。')
                yield event


async def response_updates(key,payload,timeout=IMAGE_TIMEOUT,*,transport=None,use_system_network=False,heartbeat=10):
    """Emit text/progress and each completed image once, even if repeated in the terminal event."""
    answer='';stage='thinking';seen=set();last_emit=0.;image_started=False;terminal=False
    pending=None
    events=_events(key,payload,timeout,transport,use_system_network)
    try:
        with anyio.fail_after(timeout):
            yield dict(answer=answer,state='running',error='',stage=stage,images=[])
            while True:
                if pending is None: pending=asyncio.create_task(anext(events))
                done,_=await asyncio.wait({pending},timeout=heartbeat)
                if not done:
                    yield dict(answer=answer,state='running',error='',stage=stage,images=[])
                    continue
                try: event=pending.result()
                except StopAsyncIteration: break
                finally: pending=None
                kind=event.get('type','')
                fresh=[];changed=False
                if kind in ('response.failed','error'):
                    detail=event.get('error') or event.get('response',{}).get('error') or event
                    raise ChatError(502,safe_error(502,detail))
                if kind.startswith('response.image_generation_call.'):
                    image_started=True;stage='generating';changed=True
                if kind in ('response.output_text.delta','response.refusal.delta'):
                    delta=event.get('delta','')
                    if isinstance(delta,str): answer+=delta
                    stage='replying'
                items=[]
                if kind in ('response.output_item.added','response.output_item.done'):
                    item=event.get('item',{})
                    if item.get('type')=='image_generation_call':
                        image_started=True;stage='generating';changed=True
                    if kind.endswith('.done'): items=[item]
                if kind in ('response.completed','response.incomplete'):
                    response=event.get('response',{})
                    items=response.get('output',[])
                    text=''.join(part.get('text',part.get('refusal','')) for item in items
                                 if item.get('type')=='message' for part in item.get('content',[])
                                 if part.get('type') in ('output_text','refusal'))
                    if text: answer=text
                    terminal=True
                for item in items:
                    if item.get('type')!='image_generation_call': continue
                    image_started=True
                    encoded=item.get('result')
                    if not isinstance(encoded,str) or not encoded: continue
                    if len(encoded)>MAX_IMAGE_BYTES*4//3+8:
                        raise ChatError(502,'生成图片超过 20 MB，未能保存，请尝试较小尺寸。')
                    raw=base64.b64decode(encoded,validate=True)
                    key_id=hashlib.sha256(str(item.get('id','')).encode()+raw).hexdigest()[:48]
                    if key_id in seen: continue
                    if len(seen)>=4: raise ChatError(502,'本次生成超过四张，已保留先收到的图片。')
                    if not raw or len(raw)>MAX_IMAGE_BYTES: raise ChatError(502,'图片结果无效。')
                    seen.add(key_id);fresh.append(dict(id=key_id,content=raw));stage='saving';changed=True
                if len(answer)>MAX_ANSWER:
                    answer=answer[:MAX_ANSWER]
                    raise ChatError(502,'回复过长，已保留收到的内容。')
                if fresh or changed or time.monotonic()-last_emit>=.25:
                    yield dict(answer=answer,state='running',error='',stage=stage,images=fresh)
                    last_emit=time.monotonic()
                if terminal:
                    if image_started and not seen:
                        raise ChatError(502,'图片工具未返回可用图片，本次未生成完成。')
                    if not answer.strip() and not seen:
                        raise ChatError(502,'未收到有效回复或图片。')
                    notice='已达到本次输出上限，以上内容已保存。' if kind=='response.incomplete' else ''
                    yield dict(answer=answer,state='done',error=notice,stage='done',images=[])
                    return
            raise ChatError(502,'连接中断，已保留收到的内容和已完成的图片；不会自动重新生成。')
    except ChatError as exc:
        yield dict(answer=answer,state='error',error=str(exc),stage=stage,images=[])
    except (httpx.ConnectError,httpx.ConnectTimeout):
        yield dict(answer=answer,state='interrupted',error='未能连接到模型服务，已尝试恢复连接；本次未建立生成连接，可以稍后重试。',stage=stage,images=[])
    except (httpx.ReadTimeout,TimeoutError):
        yield dict(answer=answer,state='interrupted',error='等待模型回复超时，已保留收到的内容和图片；不会自动重复生成。',stage=stage,images=[])
    except (httpx.HTTPError,TimeoutError,ValueError,TypeError,AttributeError):
        yield dict(answer=answer,state='interrupted',error='连接中断，已保留收到的内容和已完成的图片；不会自动重新生成。',stage=stage,images=[])
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending,return_exceptions=True)
        await events.aclose()
