"""Private delivery journal: retry Hub receipts, never retry a model generation."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import httpx


def atomic(path, content):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,name=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(content);stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


class Delivery:
    def __init__(self,client,root,job=None,*,path=None):
        self.client=client;self.root=Path(root).resolve();self.lock=asyncio.Lock();self.finished=False
        if path is not None:
            self.path=Path(path).resolve()
            if not self.path.is_relative_to(self.root) or self.path.name!='delivery.json':
                raise ValueError('invalid delivery path')
            self.data=json.loads(self.path.read_text(encoding='utf-8'))
        else:
            self.path=self.root/(str(int(job['turn_id']))+'-'+hashlib.sha256(job['claim'].encode()).hexdigest()[:16])/'delivery.json'
            self.data=dict(turn_id=job['turn_id'],claim=job['claim'],seq=0,images=[],
                           snapshot=dict(answer='',state='running',error='',stage='thinking'))
        if type(self.data['turn_id']) is not int or not re.fullmatch(r'[A-Za-z0-9_-]{16,80}',self.data['claim']):
            raise ValueError('invalid delivery receipt')
        self.persist()

    def persist(self):
        atomic(self.path,json.dumps(self.data,ensure_ascii=False).encode())

    def update(self, update):
        for image in update.get('images',[]):
            key=image['id']
            if not re.fullmatch('[a-f0-9]{48}',key): raise ValueError('invalid image identity')
            raw=image['content'];digest=hashlib.sha256(raw).hexdigest()
            previous=next((item for item in self.data['images'] if item['id']==key),None)
            if previous:
                if previous['sha256']!=digest: raise ValueError('image identity changed')
                continue
            if len(self.data['images'])>=4: raise ValueError('too many images')
            atomic(self.path.parent/(key+'.png'),raw)
            self.data['images'].append(dict(id=key,sha256=digest,uploaded=False))
        self.data['snapshot']={key:update[key] for key in ('answer','state','error','stage')}
        self.persist()

    async def report(self):
        async with self.lock:
            if self.finished:return True
            snapshot=dict(self.data['snapshot'])
            all_saved=all(item['uploaded'] for item in self.data['images'])
            if not all_saved:
                snapshot.update(state='running',stage='saving',error='图片已在连接电脑保存，正在恢复传输。'
                                if self.data.get('upload_delayed') else '')
            self.data['seq']+=1;self.persist()
            snapshot.update(seq=self.data['seq'],claim=self.data['claim'])
            try:
                response=await self.client.post('api/instant-chat/device/'+str(self.data['turn_id'])+'/update',json=snapshot)
                response.raise_for_status()
                if response.json().get('received') is not True:return False
            except (httpx.HTTPError,ValueError):
                return False
            if snapshot['state']!='running' and all_saved:
                self.finished=True
                self.cleanup()
            return True

    async def flush(self):
        if self.finished:return True
        for item in self.data['images']:
            if item['uploaded']:continue
            if not re.fullmatch('[a-f0-9]{48}',item['id']):raise ValueError('invalid stored image')
            raw=(self.path.parent/(item['id']+'.png')).read_bytes()
            if hashlib.sha256(raw).hexdigest()!=item['sha256']:raise ValueError('damaged delivery image')
            try:
                response=await self.client.post('api/instant-chat/device/'+str(self.data['turn_id'])+'/images/'+item['id'],
                    content=raw,headers={'Content-Type':'image/png','X-Chat-Claim':self.data['claim']},timeout=60)
                response.raise_for_status()
                if not response.json().get('output',{}).get('id'):break
                item['uploaded']=True;self.persist()
            except (httpx.HTTPError,ValueError):
                self.data['upload_delayed']=True;self.persist()
                break
        await self.report()
        return self.finished

    def interrupted(self):
        if self.data['snapshot']['state']=='running':
            self.data['snapshot'].update(state='interrupted',error='连接程序重启，已保留收到的内容和图片；未自动重新生成。')
            self.persist()

    def cleanup(self):
        # Delete only this journal's verified files, never an arbitrary recursive directory.
        for item in self.data['images']:
            if not re.fullmatch('[a-f0-9]{48}',item['id']):raise ValueError('invalid cleanup image')
            path=self.path.parent/(item['id']+'.png')
            if not path.resolve().is_relative_to(self.root):raise ValueError('escaped delivery root')
            path.unlink(missing_ok=True)
        self.path.unlink(missing_ok=True)
        try:self.path.parent.rmdir()
        except OSError:pass


async def recover_deliveries(client,root,active):
    # Persisting an attempted journal updates its mtime. Oldest-first sweeps rotate
    # past blocked receipts instead of repeatedly selecting the same first 32.
    candidates=[]
    for path in Path(root).glob('*/delivery.json'):
        try:candidates.append((path.stat().st_mtime_ns,str(path),path))
        except OSError:continue
    attempted=0
    for _,__,path in sorted(candidates):
        if attempted>=32:break
        try:
            data=json.loads(path.read_text(encoding='utf-8'))
            if data['turn_id'] in active:continue
            delivery=Delivery(client,root,path=path)
            attempted+=1
            delivery.interrupted()
            await delivery.flush()
        except (OSError,ValueError,KeyError,TypeError):
            # Preserve unreadable private receipts for inspection; never turn them into new work.
            continue
