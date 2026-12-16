"""Durable, task-bound MinerU notifications; no network I/O in the receiver."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlsplit

from src.cancellation import check_cancelled
from .store import now

CALLBACK_PATH = '/api/mineru/callback/'
MAX_CALLBACK_BYTES = 1024 * 1024


class CallbackError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class CallbackInbox:
    def __init__(self, store):
        self.store = store

    def channel(self, job_id, *, uid='', public_url=''):
        return CallbackChannel(self, job_id, uid, public_url)

    def receive(self, registration, envelope):
        if not isinstance(envelope, dict):
            raise CallbackError(422, '回调请求格式无效')
        checksum, content = envelope.get('checksum'), envelope.get('content')
        if (not isinstance(checksum, str) or not re.fullmatch('[0-9a-fA-F]{64}', checksum)
                or not isinstance(content, str)):
            raise CallbackError(422, '回调需要 checksum 和原始 content 字符串')
        with self.store.mutation_guard(), self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM mineru_callbacks WHERE id=?', (registration,)).fetchone()
            if row is None:
                raise CallbackError(404, '回调任务不存在或已清除')
            try:
                expected = hashlib.sha256((row['uid'] + row['seed'] + content).encode('utf-8')).hexdigest()
            except UnicodeEncodeError:
                raise CallbackError(422, '回调内容必须为 UTF-8') from None
            if not hmac.compare_digest(expected, checksum.lower()):
                raise CallbackError(403, '回调签名验证失败')
            try:
                data = json.loads(content)
            except (ValueError, RecursionError):
                raise CallbackError(422, '回调 content 不是有效 JSON') from None
            if not isinstance(data, dict):
                raise CallbackError(422, '回调 content 必须为对象')
            # Batch data is documented. Some notifications contain one task's
            # data directly; both forms must carry the exact submitted data_id.
            batch_id = data.get('batch_id')
            items = data.get('extract_result') if 'extract_result' in data else [data]
            if not isinstance(items, list) or not items or len(items) > 200:
                raise CallbackError(422, '回调结果列表无效')
            matches = [item for item in items if isinstance(item, dict) and item.get('data_id') == row['data_id']]
            if len(matches) != 1:
                raise CallbackError(422, '回调文件标识不匹配')
            if ('extract_result' in data and (not isinstance(batch_id, str) or not batch_id)):
                raise CallbackError(422, '回调批次标识缺失')
            if batch_id is not None and (not isinstance(batch_id, str) or
                                        (row['batch_id'] and batch_id != row['batch_id'])):
                raise CallbackError(409, '回调批次不匹配')
            item = matches[0]
            state = item.get('state')
            if state not in ('done', 'failed', 'pending', 'running', 'converting', 'waiting-file'):
                raise CallbackError(422, '回调任务状态无效')
            if state == 'done':
                url = item.get('full_zip_url')
                try:
                    parsed = urlsplit(url) if isinstance(url, str) else None
                    valid_url = parsed and parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username and not parsed.password
                except ValueError:
                    valid_url = False
                if not valid_url:
                    raise CallbackError(422, '回调结果下载地址无效')
            # First terminal result wins; late pending and repeated deliveries
            # are acknowledged without resurrecting an already consumed ZIP.
            if state in ('done', 'failed') and not row['result_json'] and not row['consumed']:
                safe_item = {key: item[key] for key in ('data_id', 'state', 'full_zip_url') if key in item}
                payload = json.dumps({'batch_id': batch_id, 'extract_result': [safe_item]}, ensure_ascii=False)
                db.execute('UPDATE mineru_callbacks SET result_json=?,received_at=? WHERE id=?',
                           (payload, now(), registration))
        # Commit precedes acknowledgment/wakeup. This remains recoverable even
        # if the process exits between the commit and notifying the waiter.
        with self.store.callback_signal:
            self.store.callback_signal.notify_all()


class CallbackChannel:
    def __init__(self, inbox, job_id, uid, public_url):
        self.inbox, self.store, self.job_id = inbox, inbox.store, job_id
        self.uid, self.public_url = uid, public_url.rstrip('/')

    def register(self, data_id, registration=None):
        with self.store.mutation_guard(), self.store.db() as db:
            if registration:
                row = db.execute('SELECT * FROM mineru_callbacks WHERE id=? AND job_id=?',
                                 (registration, self.job_id)).fetchone()
                if row and row['data_id'] == data_id:
                    return registration, {'callback': row['callback_url'], 'seed': row['seed']}
            if not (self.uid and self.public_url):
                return None, {}
            registration, seed = secrets.token_hex(24), secrets.token_hex(32)
            callback_url = self.public_url + CALLBACK_PATH + registration
            db.execute('INSERT INTO mineru_callbacks (id,job_id,data_id,uid,seed,callback_url) VALUES (?,?,?,?,?,?)',
                       (registration, self.job_id, data_id, self.uid, seed, callback_url))
            return registration, {'callback': callback_url, 'seed': seed}

    def bind(self, registration, batch_id, data_id):
        with self.store.mutation_guard(), self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM mineru_callbacks WHERE id=? AND job_id=?',
                             (registration, self.job_id)).fetchone()
            if row is None or row['data_id'] != data_id:
                return False
            if row['batch_id'] and row['batch_id'] != batch_id:
                raise ValueError('MinerU 回调登记与远端批次不匹配')
            # A callback may beat the POST response to this process. Bind only
            # after the official submission response confirms the batch ID.
            received_batch = json.loads(row['result_json']).get('batch_id') if row['result_json'] else None
            if received_batch and received_batch != batch_id:
                db.execute('UPDATE mineru_callbacks SET result_json=NULL,received_at=NULL WHERE id=?', (registration,))
            db.execute('UPDATE mineru_callbacks SET batch_id=? WHERE id=?', (batch_id, registration))
            return True

    def result(self, registration):
        with self.store.db() as db:
            row = db.execute('SELECT result_json,batch_id FROM mineru_callbacks WHERE id=? AND job_id=?',
                             (registration, self.job_id)).fetchone()
        if row and row['result_json'] and row['batch_id']:
            return json.loads(row['result_json'])
        return None

    def wait(self, registration, seconds):
        deadline = time.monotonic() + seconds
        # Recheck under the condition to close the read-result / wait race.
        with self.store.callback_signal:
            if self.result(registration):
                return
            while time.monotonic() < deadline:
                check_cancelled()
                if self.store.callback_signal.wait(min(.5, max(0, deadline - time.monotonic()))):
                    return
        check_cancelled()

    def consumed(self, registration):
        with self.store.mutation_guard(), self.store.db() as db:
            db.execute('UPDATE mineru_callbacks SET consumed=1,result_json=NULL WHERE id=? AND job_id=?',
                       (registration, self.job_id))
