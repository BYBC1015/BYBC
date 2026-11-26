"""Outbound OpenAI connection for the owner's explicitly bound Hub device."""
import argparse
import asyncio
from pathlib import Path
import time
from urllib.parse import urlsplit

import httpx

from codex_hub.instant_chat import completion_updates, MODELS
from .config import load_config


OPENAI = 'https://api.openai.com/v1'


async def available():
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            response = await client.get(OPENAI+'/models')
            return response.status_code in (200,401)
    except (httpx.HTTPError,OSError):
        return False


async def handle(client, job, *, transport=None):
    payload = job['payload']
    if MODELS.get(payload.get('model'), ('',))[0] != 'openai':
        return
    path = 'api/instant-chat/device/' + str(int(job['turn_id'])) + '/update'
    seq = 0
    # Only this constant HTTPS model endpoint receives the API key. Hub requests use device authentication.
    async for answer, state, error in completion_updates(OPENAI+'/chat/completions',job.pop('key'),payload,
            min(600,max(5,float(job['timeout']))),transport=transport,use_system_network=True):
        seq += 1
        snapshot = dict(claim=job['claim'],seq=seq,answer=answer,state=state,error=error)
        for attempt in range(1 if state=='running' else 3):
            try:
                response = await client.post(path,json=snapshot)
                response.raise_for_status()
                break
            except httpx.HTTPError:
                if attempt < 2 and state!='running':
                    await asyncio.sleep(1+attempt)


async def serve(config):
    if urlsplit(config.hub).scheme != 'https':
        raise ValueError('A trusted HTTPS Hub is required')
    transport = httpx.AsyncHTTPTransport(local_address=config.hub_source_ip) if config.hub_source_ip else None
    async with httpx.AsyncClient(base_url=config.hub.rstrip('/')+'/',headers={'Authorization':'Bearer '+config.token},
                                 transport=transport,follow_redirects=False,timeout=15) as client:
        await poll(client)


async def poll(client):
    inflight = set()
    probe_at = 0
    reachable = False
    while True:
        if time.monotonic() >= probe_at:
            reachable = await available()
            probe_at = time.monotonic() + (300 if reachable else 20)
        if not reachable:
            await asyncio.sleep(5)
            continue
        try:
            reply = await client.post('api/instant-chat/device/claim', json={'capacity':len(inflight)<2,'wait':True})
            reply.raise_for_status()
            job = reply.json().get('job')
            if job:
                task = asyncio.create_task(handle(client,job))
                inflight.add(task)
                def settled(done):
                    inflight.discard(done)
                    if not done.cancelled():
                        done.exception()
                task.add_done_callback(settled)
        except (httpx.HTTPError,OSError,ValueError):
            await asyncio.sleep(8)


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--config',type=Path,required=True)
    asyncio.run(serve(load_config(parser.parse_args().config)))
