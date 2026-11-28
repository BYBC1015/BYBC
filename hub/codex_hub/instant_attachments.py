"""Private, immutable attachments for API chats (independent of project tasks)."""
from __future__ import annotations

import base64
import hashlib
import io
import os
from pathlib import Path
import re
import tempfile

from PIL import Image, ImageOps

from .instant_chat import ChatError, identifier
from .repository import utc_now

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_FILES = 4
MAX_TEXT = 32000
MAX_CONTEXT_BYTES = 32 * 1024 * 1024
TEXT_SUFFIXES = {'.txt', '.md', '.csv', '.json', '.log', '.py', '.js', '.ts', '.yaml', '.yml', '.xml', '.html', '.css', '.sql'}
IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.tif', '.tiff'}


def initialize_attachments(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS hub_instant_attachments (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            id TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL,
            size INTEGER NOT NULL, kind TEXT NOT NULL, mime TEXT NOT NULL,
            model_size INTEGER NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(user_id,id)
        );
        CREATE TABLE IF NOT EXISTS hub_instant_turn_attachments (
            turn_id INTEGER NOT NULL REFERENCES hub_instant_turns(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL, attachment_id TEXT NOT NULL, position INTEGER NOT NULL,
            PRIMARY KEY(turn_id,position), UNIQUE(turn_id,attachment_id),
            FOREIGN KEY(user_id,attachment_id) REFERENCES hub_instant_attachments(user_id,id)
        );
        CREATE TABLE IF NOT EXISTS hub_instant_outputs (
            turn_id INTEGER NOT NULL REFERENCES hub_instant_turns(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL, attachment_id TEXT NOT NULL, position INTEGER NOT NULL,
            PRIMARY KEY(turn_id,position), UNIQUE(turn_id,attachment_id),
            FOREIGN KEY(user_id,attachment_id) REFERENCES hub_instant_attachments(user_id,id)
        );
    ''')


def attachment_ids(data):
    ids = data.get('attachments', [])
    if not isinstance(ids, list) or len(ids) > MAX_FILES:
        raise ChatError(422, '每条消息最多添加 4 个附件。')
    ids = [identifier(value) for value in ids]
    if len(set(ids)) != len(ids):
        raise ChatError(422, '同一附件不需要重复添加。')
    return ids


def safe_name(name):
    name = re.sub(r'[\x00-\x1f\x7f]', '', str(name)).replace('\\', '/').split('/')[-1].strip()
    if not name or len(name) > 180:
        raise ChatError(422, '请使用不超过 180 个字符的文件名。')
    return name


def prepare(name, raw):
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ChatError(413, '文件不能为空，单个文件请控制在 20 MB 以内。')
    suffix = Path(name).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        try:
            with Image.open(io.BytesIO(raw)) as source:
                if source.width * source.height > 80_000_000:
                    raise ChatError(413, '图片分辨率过高，请缩小到 8000 万像素以内后添加。')
                if getattr(source, 'n_frames', 1) > 1:
                    raise ChatError(422, '请将动态图导出为需要分析的静态图片后添加。')
                if source.format == 'JPEG':
                    source.draft('RGB', (2560, 2560))
                source.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
                with ImageOps.exif_transpose(source) as oriented:
                    if 'A' in oriented.getbands() or 'transparency' in oriented.info:
                        result=io.BytesIO()
                        with oriented.convert('RGBA') as transparent:
                            transparent.save(result,format='PNG')
                        return 'image','image/png',result.getvalue()
                    with oriented.convert('RGBA') as rgba, Image.new('RGB', rgba.size, 'white') as picture:
                        picture.paste(rgba, mask=rgba.getchannel('A'))
                        result = io.BytesIO()
                        picture.save(result, format='JPEG', quality=90)
            return 'image', 'image/jpeg', result.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError):
            raise ChatError(422, '无法读取这张图片，请重新导出为 JPG、PNG 或 WebP。') from None
    if suffix == '.pdf':
        if not raw.startswith(b'%PDF-') or b'%%EOF' not in raw[-4096:]:
            raise ChatError(422, '无法读取这个 PDF，请检查文件是否完整。')
        if b'/Encrypt' in raw:
            raise ChatError(422, '请先移除 PDF 的密码保护，再添加到聊天。')
        return 'pdf', 'application/pdf', raw
    if suffix in TEXT_SUFFIXES:
        try:
            if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
                content = raw.decode('utf-16')
            else:
                try:
                    content = raw.decode('utf-8-sig')
                except UnicodeError:
                    content = raw.decode('gb18030')
        except UnicodeError:
            raise ChatError(422, '无法读取文件编码，请另存为 UTF-8 文本后添加。') from None
        if '\x00' in content or not content.strip():
            raise ChatError(422, '文件没有可读取的文本，请检查文件格式。')
        if len(content) > MAX_TEXT:
            raise ChatError(413, '文本文件超过 32000 字，请拆分后添加，或转为 PDF。')
        return 'text', 'text/plain; charset=utf-8', content.encode('utf-8')
    raise ChatError(422, '暂不支持这种文件。请添加 JPG、PNG、WebP 等静态图片、PDF 或文本文件。')


class AttachmentStore:
    def __init__(self, settings):
        self.root = Path(settings.data_dir) / '.private' / 'instant-attachments'

    def path(self, user_id, key, *, original=False):
        return self.root / str(int(user_id)) / (identifier(key) + ('.original' if original else '.input'))

    @staticmethod
    def public(row):
        return {key: row[key] for key in ('id', 'name', 'size', 'kind')}

    def get(self, db, user_id, key):
        row = db.execute('SELECT * FROM hub_instant_attachments WHERE user_id=? AND id=?',
                         (user_id, identifier(key))).fetchone()
        if not row:
            raise ChatError(404, '附件不存在或不属于当前账号，请重新添加。')
        return row

    def receipt(self, db, user_id, key):
        return self.public(self.get(db, user_id, key))

    def save(self, db, user_id, key, name, raw):
        key, name = identifier(key), safe_name(name)
        digest = hashlib.sha256(raw).hexdigest()
        old = db.execute('SELECT * FROM hub_instant_attachments WHERE user_id=? AND id=?', (user_id, key)).fetchone()
        if old:
            if old['sha256'] != digest or old['name'] != name:
                raise ChatError(409, '上传编号已用于另一个文件，请重新选择文件。')
            return self.public(old)
        kind, mime, prepared = prepare(name, raw)
        path = self.path(user_id, key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM hub_instant_attachments WHERE user_id=? AND id=?', (user_id, key)).fetchone()
            if old:
                if old['sha256'] != digest or old['name'] != name:
                    raise ChatError(409, '上传编号已用于另一个文件，请重新选择文件。')
                return self.public(old)
            paths = []
            try:
                for target, content in [(self.path(user_id, key, original=True), raw), (path, prepared)]:
                    fd, temporary = tempfile.mkstemp(dir=path.parent)
                    try:
                        with os.fdopen(fd, 'wb') as stream:
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, target)
                        paths.append(target)
                    finally:
                        Path(temporary).unlink(missing_ok=True)
                db.execute('INSERT INTO hub_instant_attachments VALUES (?,?,?,?,?,?,?,?,?)',
                           (user_id, key, name, digest, len(raw), kind, mime, len(prepared), utc_now()))
            except Exception:
                for target in paths:
                    target.unlink(missing_ok=True)
                raise
        return self.receipt(db, user_id, key)

    def for_turn(self, db, user_id, turn_id):
        return db.execute('''SELECT a.* FROM hub_instant_turn_attachments t
            JOIN hub_instant_attachments a ON a.id=t.attachment_id AND a.user_id=t.user_id
            WHERE t.turn_id=? AND t.user_id=? ORDER BY t.position''', (turn_id, user_id)).fetchall()

    def outputs(self, db, user_id, turn_id):
        return db.execute('''SELECT a.* FROM hub_instant_outputs t
            JOIN hub_instant_attachments a ON a.id=t.attachment_id AND a.user_id=t.user_id
            WHERE t.turn_id=? AND t.user_id=? ORDER BY t.position''',(turn_id,user_id)).fetchall()

    def save_output(self, db, user_id, turn_id, key, raw):
        identifier(key)
        if not db.execute('SELECT 1 FROM hub_instant_turns WHERE id=? AND user_id=?',(turn_id,user_id)).fetchone():
            raise ChatError(404,'没有找到对应的聊天消息。')
        # Output requests are immutable and owner scoped, including retries after a lost upload receipt.
        key=hashlib.sha256(f'{turn_id}:{key}'.encode()).hexdigest()
        rows=self.outputs(db,user_id,turn_id)
        if len(rows)>=4 and not any(row['id']==key for row in rows):
            raise ChatError(422,'每条消息最多保存四张生成图片。')
        if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ChatError(422,'图片工具未返回有效 PNG 文件。')
        result=self.save(db,user_id,key,f'Hub-image-{turn_id}-{key[:8]}.png',raw)
        with db:
            db.execute('BEGIN IMMEDIATE')
            rows=self.outputs(db,user_id,turn_id)
            if not any(row['id']==key for row in rows):
                if len(rows)>=4: raise ChatError(422,'每条消息最多保存四张生成图片。')
                db.execute('INSERT INTO hub_instant_outputs VALUES (?,?,?,?)',(turn_id,user_id,key,len(rows)))
        return result

    def validate(self, db, user_id, ids, provider):
        rows = [self.get(db, user_id, key) for key in ids]
        if provider != 'openai' and any(row['kind'] != 'text' for row in rows):
            raise ChatError(422, '当前 DeepSeek 接口仅接收文本文件；图片或 PDF 请切换到 GPT，附件会保留。')
        if sum(row['model_size'] for row in rows) > MAX_CONTEXT_BYTES:
            raise ChatError(413, '本条消息的附件内容过大，请分成两条消息发送。')
        if any(not self.path(user_id, row['id']).is_file() for row in rows):
            raise ChatError(422, '附件文件暂时无法读取，请重新添加后发送。')
        return rows

    def content(self, user_id, question, rows, provider):
        if not rows:
            return question
        parts = [{'type': 'text', 'text': question or '请查看并分析这些附件。'}]
        for row in rows:
            if row['kind'] != 'text' and provider != 'openai':
                parts.append({'type': 'text', 'text': f"[此前的附件：{row['name']}。当前模型不能查看此附件，不要推测其内容。]"})
                continue
            try:
                data = self.path(user_id, row['id']).read_bytes()
            except OSError:
                raise ChatError(422, '对话中的附件暂时无法读取，请重新添加后发送。') from None
            if row['kind'] == 'text':
                parts.append({'type': 'text', 'text': f"附件 {row['name']}：\n" + data.decode('utf-8')})
            elif row['kind'] == 'image':
                parts.append({'type': 'image_url', 'image_url': {
                    'url': 'data:'+row['mime']+';base64,' + base64.b64encode(data).decode(), 'detail': 'auto'}})
            else:
                parts.append({'type': 'file', 'file': {'filename': row['name'],
                    'file_data': 'data:application/pdf;base64,' + base64.b64encode(data).decode()}})
        # DeepSeek's text interface does not accept multimodal content arrays.
        return '\n\n'.join(part['text'] for part in parts) if provider != 'openai' else parts
