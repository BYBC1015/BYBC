"""Outbound OpenAI connection for the owner's explicitly bound Hub device."""
import argparse
import asyncio
import hashlib
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

import httpx

from codex_hub.instant_chat import completion_updates, MODELS
from codex_hub.instant_openai import PROTOCOL, response_updates
from .instant_delivery import Delivery, recover_deliveries
from .config import load_config


OPENAI = 'https://api.openai.com/v1'
MAX_CONCURRENT_TURNS = 4


async def available():
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            response = await client.get(OPENAI+'/models')
            return response.status_code in (200,401)
    except (httpx.HTTPError,OSError):
        return False


async def handle(client, job, *, transport=None, outbox=None):
    payload = job['payload']
    if MODELS.get(payload.get('model'), ('',))[0] != 'openai':
        return
    if job.get('protocol')==PROTOCOL:
        await handle_images(client,job,transport=transport,outbox=outbox)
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


async def handle_images(client,job,*,transport=None,outbox=None):
    temporary=tempfile.TemporaryDirectory(prefix='hub-instant-test-') if outbox is None else None
    delivery=Delivery(client,outbox or temporary.name,job)
    async def heartbeat():
        while not delivery.finished:
            await asyncio.sleep(10)
            await delivery.report()
    beat=asyncio.create_task(heartbeat())
    try:
        async for update in response_updates(job.pop('key'),job['payload'],min(900,max(30,float(job['timeout']))),
                                             transport=transport,use_system_network=True):
            delivery.update(update)
            if update['images'] or update['state']!='running':
                await delivery.flush()
            else:
                await delivery.report()
    except (OSError,ValueError):
        delivery.interrupted()
        await delivery.report()
    finally:
        beat.cancel();await asyncio.gather(beat,return_exceptions=True)
        if temporary is not None:temporary.cleanup()


async def serve(config,*,outbox=None):
    if urlsplit(config.hub).scheme != 'https':
        raise ValueError('A trusted HTTPS Hub is required')
    transport = httpx.AsyncHTTPTransport(local_address=config.hub_source_ip) if config.hub_source_ip else None
    async with httpx.AsyncClient(base_url=config.hub.rstrip('/')+'/',headers={'Authorization':'Bearer '+config.token},
                                 transport=transport,follow_redirects=False,timeout=15) as client:
        await poll(client,outbox=outbox)


async def poll(client,*,outbox=None):
    inflight = set()
    active=set()
    capacity_changed=asyncio.Event()
    probe_at = 0
    reachable = False
    async def recover():
        while True:
            if outbox is not None:await recover_deliveries(client,outbox,active)
            await asyncio.sleep(20)
    recovery=asyncio.create_task(recover())
    try:
        while True:
            if time.monotonic() >= probe_at:
                reachable = await available()
                probe_at = time.monotonic() + (300 if reachable else 20)
            if not reachable:
                await asyncio.sleep(5)
                continue
            try:
                capacity_changed.clear()
                capacity = len(inflight)<MAX_CONCURRENT_TURNS
                reply = await client.post('api/instant-chat/device/claim', json={'capacity':capacity,'wait':capacity,'image_tools':True})
                reply.raise_for_status()
                job = reply.json().get('job')
                if job:
                    active.add(job['turn_id'])
                    task = asyncio.create_task(handle(client,job,outbox=outbox))
                    inflight.add(task)
                    def settled(done,turn_id=job['turn_id']):
                        inflight.discard(done)
                        active.discard(turn_id)
                        capacity_changed.set()
                        if not done.cancelled():
                            done.exception()
                    task.add_done_callback(settled)
                elif not capacity:
                    # Keep presence fresh, but wake as soon as one of our own tasks finishes.
                    try: await asyncio.wait_for(capacity_changed.wait(),timeout=8)
                    except asyncio.TimeoutError: pass
            except (httpx.HTTPError,OSError,ValueError):
                await asyncio.sleep(8)
    finally:
        recovery.cancel()
        for task in inflight:task.cancel()
        await asyncio.gather(recovery,*inflight,return_exceptions=True)


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--config',type=Path,required=True)
    config_path=parser.parse_args().config
    config=load_config(config_path)
    scope=hashlib.sha256((config.hub+'\n'+config.token).encode()).hexdigest()[:24]
    asyncio.run(serve(config,outbox=config_path.parent/'instant-chat-deliveries'/scope))
