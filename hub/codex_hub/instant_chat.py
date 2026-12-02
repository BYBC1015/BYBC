"""Personal API conversations. An instant turn never enters the agent task queue."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path

import anyio
import httpx

from .db import connect_database
from .repository import utc_now
from .server_ai import ProviderConfig, completion_endpoint, _utc_day_start


MODELS = {
    'gpt-6-astra': ('openai', 'GPT-6 Astra'),
    'gpt-6.2-astra': ('openai', 'GPT-6.2 Astra'),
    'deepseek': ('deepseek', 'DeepSeek'),
}
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
TURN_FIELDS = 'id,room,request_key,choice,model,effort,question,answer,state,error,created_at'
MAX_QUESTION = 8000
MAX_ANSWER = 64000
STALE_CONNECTION = '上次连接中断，已保留收到的文字。'


def initialize_instant_chat(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS hub_instant_turns (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            room TEXT NOT NULL, request_key TEXT NOT NULL, choice TEXT NOT NULL, provider TEXT NOT NULL,
            model TEXT NOT NULL, effort TEXT NOT NULL, shared_key INTEGER NOT NULL, question TEXT NOT NULL,
            answer TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'running', error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, touched REAL NOT NULL, UNIQUE(user_id,request_key)
        );
        CREATE INDEX IF NOT EXISTS instant_room ON hub_instant_turns(user_id,room,id);
        CREATE UNIQUE INDEX IF NOT EXISTS instant_one_writer ON hub_instant_turns(user_id,room) WHERE state='running';
        CREATE INDEX IF NOT EXISTS instant_shared_usage ON hub_instant_turns(provider,created_at) WHERE shared_key=1;
        CREATE TABLE IF NOT EXISTS hub_instant_deleted_rooms (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            room TEXT NOT NULL, deleted_at TEXT NOT NULL, PRIMARY KEY(user_id,room)
        );
        CREATE TABLE IF NOT EXISTS hub_instant_device_jobs (
            turn_id INTEGER PRIMARY KEY REFERENCES hub_instant_turns(id) ON DELETE CASCADE,
            device_id INTEGER NOT NULL REFERENCES devices(id), claim TEXT, seq INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS hub_instant_device_presence (device_id INTEGER PRIMARY KEY, seen REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS hub_instant_image_workers (device_id INTEGER PRIMARY KEY, seen REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS hub_instant_progress (
            turn_id INTEGER PRIMARY KEY REFERENCES hub_instant_turns(id) ON DELETE CASCADE,
            stage TEXT NOT NULL DEFAULT 'thinking'
        );
    """)
    from .instant_attachments import initialize_attachments
    initialize_attachments(db)


class ChatError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{12,80}', value):
        raise ChatError(422, '对话编号无效，请重新打开即时聊天。')
    return value


def selection(data):
    choice = data.get('choice')
    if not isinstance(choice, str) or choice not in MODELS:
        raise ChatError(422, '请选择列表中的模型。')
    effort = data.get('effort', 'medium') if MODELS[choice][0] == 'openai' else ''
    if MODELS[choice][0] == 'openai' and effort not in EFFORTS:
        raise ChatError(422, '请选择有效的思考强度。')
    return choice, effort


class InstantChat:
    def __init__(self, settings, *, transport=None):
        from .instant_attachments import AttachmentStore
        self.settings = settings
        self.attachments = AttachmentStore(settings)
        self.transport = transport
        self.jobs = set()
        self.wake = asyncio.Event()
        binding = Path(settings.data_dir) / '.private' / 'instant-openai-device'
        self.openai_device = int(binding.read_text().strip()) if binding.is_file() else 0

    def route_device(self, user, provider):
        return self.openai_device if provider == 'openai' and user['role'] == 'owner' else 0

    @staticmethod
    def device_online(db, device_id):
        return bool(db.execute('SELECT 1 FROM hub_instant_image_workers WHERE device_id=? AND seen>?',
                               (device_id, time.time()-45)).fetchone())

    def _preferences_path(self, user_id):
        return Path(self.settings.data_dir) / '.private' / 'instant-chat' / f'{int(user_id)}.json'

    def _preferences(self, user_id):
        try:
            prefs = json.loads(self._preferences_path(user_id).read_text(encoding='utf-8'))
            if not isinstance(prefs, dict) or not isinstance(prefs.get('keys', {}), dict):
                raise ValueError('invalid preferences')
            return prefs
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            raise ChatError(503, '暂时无法读取聊天预设，请稍后重试。') from None

    def _key(self, user, prefs, provider):
        personal = prefs.get('keys', {}).get(provider)
        if personal:
            return personal, False
        if user['role'] == 'owner':
            if provider == 'deepseek' and self.settings.server_ai_enabled:
                return self.settings.deepseek_api_key, True
            if provider == 'openai':
                return self.settings.instant_openai_api_key, True
        return '', False

    def options(self, user, repo=None):
        prefs = self._preferences(user['id'])
        choices = []
        for value, (provider, label) in MODELS.items():
            key, shared = self._key(user, prefs, provider)
            model = self.settings.deepseek_model if provider == 'deepseek' else value
            if provider == 'deepseek':
                label = 'DeepSeek ' + model[9:].replace('-', ' ').title() if model.startswith('deepseek-') else model
            choices.append(dict(id=value, provider=provider, label=label, ready=bool(key),
                                key_source=('hub' if shared else 'personal') if key else '',
                                model=model, via_device=bool(self.route_device(user,provider)),
                                device_online=self.device_online(repo.connection,self.openai_device)
                                if repo and self.route_device(user,provider) else None))
        first_ready = next((item['id'] for item in choices if item['ready']), 'gpt-6-astra')
        return dict(choices=choices, default_choice=prefs.get('choice', first_ready),
                    default_effort=prefs.get('effort', 'medium'))

    def save_preferences(self, repo, user, data):
        choice, effort = selection(data)
        provider = MODELS[choice][0]
        key = data.get('api_key', '')
        clear = data.get('clear_key', False)
        if (not isinstance(key, str) or len(key) > 4096 or (key and not re.fullmatch(r'[!-~]+', key))
                or type(clear) is not bool or (clear and key)):
            raise ChatError(422, '请检查 API 密钥格式。')
        # The writer lock also serializes edits to the same owner's private file across processes.
        with repo.connection:
            repo.connection.execute('BEGIN IMMEDIATE')
            prefs = self._preferences(user['id'])
            keys = prefs.setdefault('keys', {})
            if key:
                keys[provider] = key
            elif clear:
                keys.pop(provider, None)
            prefs['choice'] = choice
            if effort:
                prefs['effort'] = effort
            path = self._preferences_path(user['id'])
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(prefs, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, path)
            finally:
                Path(name).unlink(missing_ok=True)
        return self.options(user,repo)

    def _expire(self, db, user_id):
        from .instant_openai import IMAGE_TIMEOUT
        cutoff = time.time() - self.settings.server_ai_request_timeout_seconds - 30
        device_cutoff = time.time() - max(IMAGE_TIMEOUT, self.settings.server_ai_request_timeout_seconds) - 120
        # Waiting for capacity is not a lost model connection. A claimed image job has
        # its own longer budget, and a temporary receipt outage must not kill its result.
        stale = """user_id=? AND state='running' AND (
              (touched<? AND NOT EXISTS (SELECT 1 FROM hub_instant_device_jobs j WHERE j.turn_id=hub_instant_turns.id))
              OR (touched<? AND EXISTS (SELECT 1 FROM hub_instant_device_jobs j
                  WHERE j.turn_id=hub_instant_turns.id AND j.claim IS NOT NULL)))"""
        params=(user_id,cutoff,device_cutoff)
        if db.execute('SELECT 1 FROM hub_instant_turns WHERE '+stale+' LIMIT 1',params).fetchone():
            db.execute("UPDATE hub_instant_turns SET state='interrupted',error=? WHERE "+stale,(STALE_CONNECTION,*params))

    @staticmethod
    def room_executing(db, user_id, room):
        return bool(db.execute("""SELECT 1 FROM hub_instant_turns t
            LEFT JOIN hub_instant_device_jobs j ON j.turn_id=t.id
            WHERE t.user_id=? AND t.room=? AND t.state='running'
              AND (j.turn_id IS NULL OR j.claim IS NOT NULL) LIMIT 1""",(user_id,room)).fetchone())

    def transcript(self, repo, user, room=None):
        db = repo.connection
        if room and self.room_deleted(db,user['id'],room):
            raise ChatError(410,'这段对话已删除，请开始新对话。')
        with db:
            self._expire(db, user['id'])
        if not room:
            last = db.execute('SELECT room FROM hub_instant_turns WHERE user_id=? ORDER BY id DESC LIMIT 1',
                              (user['id'],)).fetchone()
            room = last['room'] if last else None
        turns = db.execute(f'SELECT {TURN_FIELDS} FROM hub_instant_turns WHERE user_id=? AND room=? ORDER BY id DESC LIMIT 50',
                           (user['id'], room)).fetchall()
        first = db.execute('SELECT substr(question,1,160) FROM hub_instant_turns WHERE user_id=? AND room=? ORDER BY id LIMIT 1',
                           (user['id'],room)).fetchone()
        return dict(room=room, title=self.room_title(first[0]) if first else '',
                    turns=[self.decorate(db, user['id'], r) for r in reversed(turns)])

    @staticmethod
    def room_title(question):
        return ' '.join(question.split())[:60] or '图片与文件'

    @staticmethod
    def room_deleted(db, user_id, room):
        return db.execute('SELECT 1 FROM hub_instant_deleted_rooms WHERE user_id=? AND room=?',(user_id,room)).fetchone() is not None

    def delete_room(self, repo, user, room):
        room=identifier(room)
        db=repo.connection
        with db:
            db.execute('BEGIN IMMEDIATE')
            self._expire(db,user['id'])
            if self.room_executing(db,user['id'],room):
                raise ChatError(409,'这段对话仍在生成，请等回复结束后删除。')
            # Keep a content-free fence so delayed submissions from other tabs cannot recreate a deleted room.
            db.execute('INSERT OR IGNORE INTO hub_instant_deleted_rooms VALUES (?,?,?)',(user['id'],room,utc_now()))
            db.execute('DELETE FROM hub_instant_turns WHERE user_id=? AND room=?',(user['id'],room))
        return dict(room=room,deleted=True)

    def rooms(self, repo, user, before=None, known=()):
        if before is not None and (type(before) is not int or not 0<before<2**63):
            raise ChatError(422,'对话列表页码无效。')
        db=repo.connection
        if len(known)>80:
            raise ChatError(422,'一次最多核对 80 段对话。')
        known=[identifier(key) for key in known]
        with db:
            self._expire(db,user['id'])
        rows=db.execute('''SELECT grouped.*,substr(first.question,1,160) question,last.created_at updated_at
            FROM (SELECT room,MIN(id) first_id,MAX(id) last_id,COUNT(*) turn_count,
                         MAX(CASE WHEN state='running' THEN 1 ELSE 0 END) running
                  FROM hub_instant_turns WHERE user_id=? GROUP BY room HAVING MAX(id)<?
                  ORDER BY MAX(id) DESC LIMIT 51) grouped
            JOIN hub_instant_turns first ON first.id=grouped.first_id
            JOIN hub_instant_turns last ON last.id=grouped.last_id ORDER BY grouped.last_id DESC''',
            (user['id'],before if before is not None else 2**63-1)).fetchall()
        deleted=[row['room'] for row in db.execute('SELECT room FROM hub_instant_deleted_rooms WHERE user_id=? AND room IN ('+
                 ','.join('?' for _ in known)+')',(user['id'],*known))] if known else []
        return dict(rooms=[dict(room=row['room'],title=self.room_title(row['question']),updated_at=row['updated_at'],
                              turn_count=row['turn_count'],running=bool(row['running']),
                              can_delete=not self.room_executing(db,user['id'],row['room'])) for row in rows[:50]],
                    next_before=rows[49]['last_id'] if len(rows)>50 else None,deleted_rooms=deleted)

    def decorate(self, db, user_id, row):
        progress=db.execute('SELECT stage FROM hub_instant_progress WHERE turn_id=?',(row['id'],)).fetchone()
        stage=progress['stage'] if progress else 'thinking'
        late_receipt_until=None
        if row['state']=='running' or (row['state']=='interrupted' and row['error']==STALE_CONNECTION):
            job=db.execute('''SELECT j.device_id,j.claim,t.touched FROM hub_instant_device_jobs j
                JOIN hub_instant_turns t ON t.id=j.turn_id WHERE j.turn_id=?''',(row['id'],)).fetchone()
            if row['state']=='interrupted' and job and job['claim'] is not None:
                from .instant_openai import IMAGE_TIMEOUT
                # Only this expired original claim can still receive a late terminal update.
                # Fixed server deadline (milliseconds), never extended by browser reads/reloads.
                until=job['touched']+max(IMAGE_TIMEOUT,self.settings.server_ai_request_timeout_seconds)+120+600
                if until>time.time():late_receipt_until=int(until*1000)
            elif row['state']=='running' and job and job['claim'] is None:
                stage='queued' if self.device_online(db,job['device_id']) else 'waiting_device'
            elif row['state']=='running' and job and job['touched']<time.time()-self.settings.server_ai_request_timeout_seconds-30:
                stage='reconnecting'
        return {**dict(row), 'attachments': [self.attachments.public(item)
                for item in self.attachments.for_turn(db, user_id, row['id'])],
                'outputs':[self.attachments.public(item) for item in self.attachments.outputs(db,user_id,row['id'])],
                'stage':stage,'late_receipt_until':late_receipt_until}

    def turn(self, repo, user_id, key):
        with repo.connection:
            self._expire(repo.connection, user_id)
        row = repo.connection.execute(f'SELECT {TURN_FIELDS} FROM hub_instant_turns WHERE user_id=? AND request_key=?',
                                      (user_id, key)).fetchone()
        if not row:
            raise ChatError(404, '没有找到这条消息。')
        return self.decorate(repo.connection, user_id, row)

    def start(self, repo, user, data):
        from .instant_attachments import attachment_ids
        room, request_key = identifier(data.get('room')), identifier(data.get('request_key'))
        choice, effort = selection(data)
        files = attachment_ids(data)
        question = data.get('text')
        if not isinstance(question, str) or len(question.strip()) > MAX_QUESTION or (not question.strip() and not files):
            raise ChatError(422, '请填写消息或添加附件，文字最多 8000 个字符。')
        question = question.strip()
        provider = MODELS[choice][0]
        model = self.settings.deepseek_model if provider == 'deepseek' else choice
        db = repo.connection
        with db:
            db.execute('BEGIN IMMEDIATE')
            self._expire(db, user['id'])
            if self.room_deleted(db,user['id'],room):
                raise ChatError(410,'这段对话已删除，请开始新对话。')
            existing = db.execute(f'SELECT {TURN_FIELDS} FROM hub_instant_turns WHERE user_id=? AND request_key=?',
                                  (user['id'], request_key)).fetchone()
            if existing:
                receipt = self.decorate(db, user['id'], existing)
                if ((existing['room'], existing['question'], existing['choice'], existing['effort']) != (room, question, choice, effort)
                        or [item['id'] for item in receipt['attachments']] != files):
                    raise ChatError(409, '这条消息的编号已被使用。')
                return receipt
            if db.execute("SELECT 1 FROM hub_instant_turns WHERE user_id=? AND room=? AND state='running'",
                          (user['id'], room)).fetchone():
                raise ChatError(409, '这段对话正在回复，请等待本次回复结束。')
            self.attachments.validate(db, user['id'], files, provider)
            key, shared = self._key(user, self._preferences(user['id']), provider)
            if not key:
                raise ChatError(422, '此 API 尚未配置密钥，请打开聊天预设。')
            if shared:
                if repo.count_server_ai_attempts_since(provider, _utc_day_start()) >= self.settings.server_ai_max_requests_per_day:
                    raise ChatError(429, '此 Hub API 已达到每日调用上限，可切换 API 或使用个人密钥。')
            endpoint = 'https://api.openai.com/v1/chat/completions'
            if provider == 'deepseek':
                base = self.settings.deepseek_base_url if shared else 'https://api.deepseek.com/v1'
                config = ProviderConfig(provider, 'DeepSeek', key, base, model)
                try:
                    endpoint = completion_endpoint(config, allow_custom_base_urls=shared and self.settings.server_ai_allow_custom_base_urls)
                except ValueError:
                    raise ChatError(422, 'DeepSeek 服务地址配置无效。') from None
            turn_id = db.execute("""INSERT INTO hub_instant_turns
                (user_id,room,request_key,choice,provider,model,effort,shared_key,question,created_at,touched)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (user['id'], room, request_key, choice, provider, model, effort,
                                                    int(shared), question, utc_now(), time.time())).lastrowid
            db.executemany('INSERT INTO hub_instant_turn_attachments VALUES (?,?,?,?)',
                           [(turn_id, user['id'], key, index) for index, key in enumerate(files)])
            db.execute('INSERT INTO hub_instant_progress(turn_id) VALUES (?)',(turn_id,))
            device_id = self.route_device(user, provider)
            if device_id:
                if not self.device_online(db, device_id):
                    raise ChatError(424, 'OpenAI 连接电脑当前离线。草稿已保留，可以稍后发送或切换 API。')
                db.execute('INSERT INTO hub_instant_device_jobs(turn_id,device_id) VALUES(?,?)', (turn_id,device_id))
            # Validate materialization before committing a running turn. Read failures must not strand the room.
            payload = self.payload(db,user['id'],room,turn_id,question,provider,model,effort)
        if device_id:
            self.wake.set()
            return self.turn(repo,user['id'],request_key)
        job = asyncio.create_task(self._generate(turn_id, endpoint, key, payload))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return self.turn(repo, user['id'], request_key)

    def payload(self,db,user_id,room,turn_id,question,provider,model,effort):
        from .instant_attachments import MAX_CONTEXT_BYTES
        history = db.execute("""SELECT id,question,answer FROM hub_instant_turns WHERE user_id=? AND room=?
            AND id<? AND state='done' ORDER BY id DESC LIMIT ?""",
            (user_id,room,turn_id,self.settings.server_ai_history_entries)).fetchall()
        files = self.attachments.for_turn(db,user_id,turn_id)
        messages = [{'role':'user', 'content':self.attachments.content(user_id,question,files,provider)}]
        file_budget = MAX_CONTEXT_BYTES - sum(row['model_size'] for row in files)
        budget = self.settings.server_ai_max_context_chars - len(question)
        budget -= sum(row['model_size'] for row in files if row['kind'] == 'text')
        for pair in history:
            files = self.attachments.for_turn(db,user_id,pair['id'])
            outputs = self.attachments.outputs(db,user_id,pair['id'])
            file_budget -= sum(row['model_size'] for row in files)
            file_budget -= sum(row['model_size'] for row in outputs)
            budget -= len(pair['question']) + len(pair['answer'])
            budget -= sum(row['model_size'] for row in files if row['kind'] == 'text')
            if budget < 0 or file_budget < 0:
                break
            previous = [{'role':'user', 'content':self.attachments.content(user_id,pair['question'],files,provider)},
                        {'role':'assistant', 'content':pair['answer'] or ('图片已生成。' if outputs else '')}]
            if outputs:
                previous.append({'role':'user','content':self.attachments.content(user_id,
                    '以下是上一条助手实际交付的图片，作为后续修改的参考；不需要重复生成。',outputs,provider)})
            messages[:0] = previous
        payload = {'model':model, 'messages':messages, 'stream':True}
        if provider == 'openai':
            payload.update(max_completion_tokens=self.settings.server_ai_max_output_tokens, reasoning_effort=effort, store=False)
        else:
            payload['max_tokens'] = self.settings.server_ai_max_output_tokens
        return payload

    def device_claim(self, repo, device_id, *, capacity=True, image_tools=False):
        db = repo.connection
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR REPLACE INTO hub_instant_device_presence VALUES (?,?)', (device_id,time.time()))
            if image_tools:
                db.execute('INSERT OR REPLACE INTO hub_instant_image_workers VALUES (?,?)',(device_id,time.time()))
            if not capacity or not image_tools:
                return None
            row = db.execute("""SELECT t.* FROM hub_instant_device_jobs j JOIN hub_instant_turns t ON t.id=j.turn_id
                WHERE j.device_id=? AND j.claim IS NULL AND t.state='running'
                ORDER BY t.id LIMIT 1""", (device_id,)).fetchone()
            if not row:
                return None
            user = repo.get_user(row['user_id'])
            if not user or self.route_device(user,row['provider']) != device_id:
                raise ChatError(403,'该设备未绑定此账户。')
            key = (self.settings.instant_openai_api_key if row['shared_key'] else
                   self._preferences(user['id']).get('keys',{}).get('openai',''))
            if not key:
                db.execute("UPDATE hub_instant_turns SET state='error',error='所选密钥已移除。' WHERE id=?", (row['id'],))
                return None
            try:
                payload = self.payload(db,user['id'],row['room'],row['id'],row['question'],'openai',row['model'],row['effort'])
            except ChatError as exc:
                db.execute("UPDATE hub_instant_turns SET state='error',error=? WHERE id=?", (str(exc),row['id']))
                return None
            claim = secrets.token_urlsafe(24)
            db.execute('UPDATE hub_instant_device_jobs SET claim=? WHERE turn_id=?', (claim,row['id']))
            db.execute('UPDATE hub_instant_turns SET touched=? WHERE id=?', (time.time(),row['id']))
            from .instant_openai import PROTOCOL, IMAGE_TIMEOUT
            return dict(turn_id=row['id'],claim=claim,payload=payload,key=key,protocol=PROTOCOL,
                        timeout=max(IMAGE_TIMEOUT,self.settings.server_ai_request_timeout_seconds))

    def output_owner(self, repo, device_id, turn_id, claim):
        if not isinstance(claim,str) or not 16<=len(claim)<=80:
            raise ChatError(422,'图片回执格式无效。')
        row=repo.connection.execute('''SELECT t.user_id FROM hub_instant_device_jobs j
            JOIN hub_instant_turns t ON t.id=j.turn_id WHERE j.turn_id=? AND j.device_id=? AND j.claim=?''',
            (turn_id,device_id,claim)).fetchone()
        if not row: raise ChatError(404,'此设备没有这条图片回执。')
        return row['user_id']

    def device_update(self, repo, device_id, turn_id, data):
        seq, state = data.get('seq'), data.get('state')
        answer, message, claim = data.get('answer'), data.get('error',''), data.get('claim')
        from .instant_openai import STAGES
        stage=data.get('stage','replying')
        if (type(seq) is not int or not 0 < seq <= 1000000 or state not in ('running','done','error','interrupted')
                or not isinstance(answer,str) or len(answer)>MAX_ANSWER or not isinstance(message,str) or len(message)>256
                or not isinstance(claim,str) or not 16<=len(claim)<=80 or not isinstance(stage,str) or stage not in STAGES):
            raise ChatError(422,'回复回执格式无效。')
        db=repo.connection
        with db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("""SELECT j.seq,t.state,t.error FROM hub_instant_device_jobs j JOIN hub_instant_turns t
                ON j.turn_id=t.id WHERE j.turn_id=? AND j.device_id=? AND j.claim=?""", (turn_id,device_id,claim)).fetchone()
            if not row:
                raise ChatError(404,'此设备没有这条回执。')
            recovered = row['state']=='interrupted' and row['error']==STALE_CONNECTION and state!='running'
            if row['seq']>=seq or (row['state']!='running' and not recovered):
                return False
            db.execute('UPDATE hub_instant_device_jobs SET seq=? WHERE turn_id=?',(seq,turn_id))
            db.execute('UPDATE hub_instant_turns SET state=?,answer=?,error=?,touched=? WHERE id=?',
                       (state,answer,message,time.time(),turn_id))
            db.execute('INSERT OR REPLACE INTO hub_instant_progress VALUES (?,?)',(turn_id,stage))
            return True

    async def stop(self):
        jobs = list(self.jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def _generate(self, turn_id, endpoint, key, payload):
        db = connect_database(self.settings.database_path)
        try:
            if MODELS.get(payload['model'],('',))[0]=='openai':
                from .instant_openai import response_updates, IMAGE_TIMEOUT
                user_id=db.execute('SELECT user_id FROM hub_instant_turns WHERE id=?',(turn_id,)).fetchone()['user_id']
                async for update in response_updates(key,payload,max(IMAGE_TIMEOUT,self.settings.server_ai_request_timeout_seconds),transport=self.transport):
                    for item in update['images']:
                        await anyio.to_thread.run_sync(self.attachments.save_output,db,user_id,turn_id,item['id'],item['content'])
                    with db:
                        db.execute("""UPDATE hub_instant_turns SET answer=?,state=?,error=?,touched=?
                            WHERE id=? AND state='running'""",(update['answer'],update['state'],update['error'],time.time(),turn_id))
                        db.execute('INSERT OR REPLACE INTO hub_instant_progress VALUES (?,?)',(turn_id,update['stage']))
                return
            async for answer, state, message in completion_updates(endpoint, key, payload,
                    self.settings.server_ai_request_timeout_seconds, transport=self.transport):
                with db:
                    db.execute("""UPDATE hub_instant_turns SET answer=?,state=?,error=?,touched=?
                        WHERE id=? AND state='running'""", (answer, state, message, time.time(), turn_id))
        except (ChatError,OSError):
            with db:
                db.execute("UPDATE hub_instant_turns SET state='error',error='回复结果未能完整保存，已保留收到的内容。' WHERE id=? AND state='running'",(turn_id,))
        finally:
            try:
                with db:
                    db.execute("""UPDATE hub_instant_turns SET state='interrupted',error='连接中断，已保留收到的文字。'
                        WHERE id=? AND state='running'""", (turn_id,))
            finally:
                db.close()


async def completion_updates(endpoint, key, payload, timeout, *, transport=None, use_system_network=False):
    answer = ''
    state, message = 'interrupted', '连接中断，已保留收到的文字。'
    last_write = 0.0
    finish = None
    try:
        with anyio.fail_after(timeout):
            async with httpx.AsyncClient(transport=transport, timeout=timeout,
                                         follow_redirects=False, trust_env=use_system_network) as client:
                async with client.stream('POST', endpoint, json=payload, headers={'Authorization':'Bearer '+key}) as response:
                    if response.status_code != 200:
                        raise ChatError(response.status_code, {
                            400:'模型未能接收这条消息，请检查附件格式或切换模型。',
                            401:'API 密钥无效，请更新聊天预设。', 403:'此 API 密钥没有所选模型的权限。',
                            404:'此 API 无法使用所选模型。', 402:'API 额度不足，请检查余额或切换模型。',
                            429:'API 额度不足或请求过于频繁，可稍后再试或切换模型。'
                        }.get(response.status_code, f'模型服务返回 HTTP {response.status_code}。'))
                    async for line in response.aiter_lines():
                        if not line.startswith('data:'):
                            continue
                        chunk = line[5:].strip()
                        if chunk == '[DONE]':
                            break
                        event = json.loads(chunk)
                        if not isinstance(event, dict) or 'error' in event:
                            raise ChatError(502, '模型服务中断了这次回复。')
                        for part in event.get('choices') or []:
                            if part.get('index', 0) != 0:
                                continue
                            delta = part.get('delta') or {}
                            text = delta.get('content') or delta.get('refusal') or ''
                            if isinstance(text, str):
                                answer += text
                            finish = part.get('finish_reason') or finish
                        if len(answer) > MAX_ANSWER:
                            answer = answer[:MAX_ANSWER]
                            raise ChatError(502, '回复过长，已保留收到的文字。')
                        if answer and time.monotonic() - last_write >= 0.25:
                            yield answer, 'running', ''
                            last_write = time.monotonic()
        if not answer.strip() or finish not in ('stop', 'length', 'content_filter'):
            raise ChatError(502, '未收到完整回复，可切换模型或重新发送。')
        state = 'done'
        message = {'length':'已达到本次输出上限。', 'content_filter':'模型服务提前结束了回复。'}.get(finish, '')
    except ChatError as exc:
        state, message = 'error', str(exc)
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, AttributeError):
        pass
    yield answer, state, message
