"""Local delivery failures must never create a second model request."""
import asyncio
import os
import time

import httpx
from fastapi.testclient import TestClient

from codex_bridge.instant_delivery import Delivery, recover_deliveries
from codex_hub.instant_chat import STALE_CONNECTION
from codex_hub.instant_openai import IMAGE_TIMEOUT
from test_instant_parallel import connection, send
from test_instant_chat import BASE


def test_blocked_delivery_batch_does_not_starve_later_completed_results(tmp_path):
    async def scenario():
        delivered = []
        def hub(request):
            turn_id = int(request.url.path.split('/')[-2])
            delivered.append(turn_id)
            return httpx.Response(200, json={'received':True}) if turn_id == 99 else httpx.Response(503)
        async with httpx.AsyncClient(base_url='https://fixture/', transport=httpx.MockTransport(hub)) as client:
            for turn_id in [*range(1, 34), 99]:
                delivery = Delivery(client, tmp_path, {'turn_id':turn_id, 'claim':'x'*24})
                delivery.update(dict(answer='已完成的原任务', state='done', error='', stage='done', images=[]))
                os.utime(delivery.path, (100+turn_id, 100+turn_id))
            for _ in range(2):
                await recover_deliveries(client, tmp_path, set())
            assert 99 in delivered
            assert not list(tmp_path.glob('99-*/delivery.json'))
            assert len(delivered) <= 64  # each sweep remains bounded
    asyncio.run(scenario())


def test_active_and_corrupt_delivery_files_do_not_hide_recoverable_results(tmp_path):
    async def scenario():
        delivered = []
        def hub(request):
            delivered.append(request.url.path)
            return httpx.Response(200, json={'received':True})
        async with httpx.AsyncClient(base_url='https://fixture/', transport=httpx.MockTransport(hub)) as client:
            for index in range(32):
                bad = tmp_path/f'00-{index:02d}-broken'/'delivery.json'
                bad.parent.mkdir()
                bad.write_text('{', encoding='utf-8')
            active = Delivery(client, tmp_path, {'turn_id':99, 'claim':'x'*24})
            delivery = Delivery(client, tmp_path, {'turn_id':100, 'claim':'x'*24})
            delivery.update(dict(answer='原回复', state='done', error='', stage='done', images=[]))
            await recover_deliveries(client, tmp_path, {99})
            assert delivered == ['/api/instant-chat/device/100/update']
            assert active.path.is_file()
            assert not delivery.path.exists()
            assert len(list(tmp_path.glob('*broken/delivery.json'))) == 32
    asyncio.run(scenario())


def test_late_receipt_window_only_marks_recoverable_original_claims(app, repo):
    with TestClient(app) as client:
        _, allowed, headers = connection(app, repo, client)
        turn = send(client, headers, 0)
        claim = client.post(BASE+'/device/claim', headers=allowed, json={'image_tools':True}).json()['job']
        timeout = max(IMAGE_TIMEOUT, app.state.settings.server_ai_request_timeout_seconds)+120
        touched = time.time()-timeout-1
        repo.connection.execute('UPDATE hub_instant_turns SET touched=? WHERE id=?', (touched, turn['id']))
        repo.connection.commit()
        def receipt():
            return client.get(BASE+'/turns/'+turn['request_key']).json()['turn']
        interrupted = receipt()
        assert interrupted['state'] == 'interrupted'
        deadline = interrupted['late_receipt_until']
        assert time.time()*1000 < deadline <= (time.time()+600)*1000
        assert receipt()['late_receipt_until'] == deadline  # GET cannot renew the window
        repo.connection.execute('UPDATE hub_instant_turns SET touched=? WHERE id=?', (touched-600, turn['id']))
        repo.connection.commit()
        assert receipt()['late_receipt_until'] is None
        repo.connection.execute('UPDATE hub_instant_turns SET touched=?,error=? WHERE id=?', (touched, '模型流已经中断', turn['id']))
        repo.connection.commit()
        assert receipt()['late_receipt_until'] is None
        repo.connection.execute('UPDATE hub_instant_turns SET error=? WHERE id=?', (STALE_CONNECTION, turn['id']))
        repo.connection.commit()
        queued = send(client, headers, 1)
        repo.connection.execute("UPDATE hub_instant_turns SET state='interrupted',error=? WHERE id=?", (STALE_CONNECTION, queued['id']))
        repo.connection.commit()
        assert client.get(BASE+'/turns/'+queued['request_key']).json()['turn']['late_receipt_until'] is None
        update = dict(claim=claim['claim'], seq=10, state='done', answer='原任务完成', error='', stage='done')
        assert client.post(BASE+'/device/'+str(turn['id'])+'/update', headers=allowed, json=update).json()['accepted'] is True
        final = receipt()
        assert final['state'] == 'done' and final['late_receipt_until'] is None
