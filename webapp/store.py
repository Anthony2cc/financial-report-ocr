"""SQLite transactions own queue ordering, revision checks and publication."""
from contextlib import contextmanager
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading

from src.pdf_processor import has_main_page_selection

ACTIVE = {'staged', 'queued', 'ocr', 'reconciling', 'exporting'}
PROCESSING = {'queued', 'ocr', 'reconciling', 'exporting'}
LABELS = {'staged':'待开始', 'queued':'排队中', 'ocr':'PDF切页与OCR识别中', 'reconciling':'正在核对报表金额',
          'exporting':'生成并验证 XLS 中', 'balanced':'已配平可下载', 'review':'校验未通过，可修改后重校验', 'failed':'处理失败'}

def now(): return datetime.now(timezone.utc).isoformat()
def dump(value): return json.dumps(value, ensure_ascii=False, separators=(',', ':'))

class Conflict(ValueError): pass


def complete_delivery(result):
    """A task publishes downloads only as one complete, verified scope set."""
    result = result or {}
    books = result.get('workbooks') or []
    expected = set(result.get('scopes') or []) | set(result.get('summary', {}).get('scopes', {}))
    actual = [book.get('scope') for book in books]
    exported = result.get('export') or {}
    blockers = (list(result.get('export_warnings') or [])
                + list(result.get('structural_blockers') or [])
                + list(exported.get('blockers') or []))
    return bool(result.get('summary', {}).get('all_balanced') is True
                and expected and expected <= {'consolidated', 'parent', 'standalone'}
                and len(actual) == len(set(actual)) and set(actual) == expected
                and all(book.get('verified') is True for book in books)
                and all(item.get('all_balanced') is True
                        for item in result.get('summary', {}).get('scopes', {}).values())
                and not any(item.get('severity', 'warning' if item.get('status') == 'warning' else 'blocking')
                            == 'blocking' for item in blockers)
                and (not exported or exported.get('status') == 'exported'
                     and all(exported.get('scopes', {}).get(scope) == 'exported' for scope in expected)))


class Store:
    def __init__(self, data):
        self.data = Path(data).resolve()
        self.data.mkdir(parents=True, exist_ok=True)
        self.path = self.data/'tasks.sqlite3'
        # Callback seeds and short-lived result links belong to server state.
        # Restrict before SQLite creates its WAL/SHM sidecars (same permissions).
        self.path.touch(mode=0o600, exist_ok=True)
        if os.name != 'nt':
            self.path.chmod(0o600)
        # Count complete operations, including filesystem writes outside SQLite.
        # Never hold this condition across an async upload's await points.
        self._activity = threading.Condition()
        self.callback_signal = threading.Condition()
        self._clearing = False
        self._active_operations = 0
        with self.db() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, filename TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    state TEXT NOT NULL, progress TEXT NOT NULL, config TEXT NOT NULL, pdf_sha256 TEXT NOT NULL,
                    phase1_path TEXT, requested_revision INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 0,
                    result TEXT NOT NULL DEFAULT '{}', error TEXT);
                CREATE TABLE IF NOT EXISTS queue (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                    revision INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
                    manual_selection INTEGER NOT NULL DEFAULT 0,
                    attempt INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                    UNIQUE(job_id, revision));
                CREATE TABLE IF NOT EXISTS revisions (
                    job_id TEXT NOT NULL REFERENCES jobs(id), revision INTEGER NOT NULL, result TEXT NOT NULL,
                    created_at TEXT NOT NULL, PRIMARY KEY(job_id, revision));
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                    revision INTEGER NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS jobs_created_id ON jobs(created_at DESC,id DESC);
                CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
                CREATE INDEX IF NOT EXISTS queue_state_seq ON queue(state,seq);
                CREATE INDEX IF NOT EXISTS events_job_seq ON events(job_id,seq);
                CREATE TABLE IF NOT EXISTS mineru_callbacks (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
                    data_id TEXT NOT NULL, uid TEXT NOT NULL, seed TEXT NOT NULL,
                    callback_url TEXT NOT NULL, batch_id TEXT, result_json TEXT,
                    received_at TEXT, consumed INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS mineru_callbacks_job ON mineru_callbacks(job_id);
            ''')
            queue_columns={row['name'] for row in db.execute('PRAGMA table_info(queue)')}
            if 'manual_selection' not in queue_columns:
                db.execute('ALTER TABLE queue ADD COLUMN manual_selection INTEGER NOT NULL DEFAULT 0')
                # Upgrade existing pending/running jobs once so their saved
                # page configuration keeps the same manual-first behavior.
                rows=list(db.execute("SELECT q.seq,j.config FROM queue q JOIN jobs j ON j.id=q.job_id "
                                     "WHERE q.state IN ('queued','running')"))
                for row in rows:
                    try:
                        selected=has_main_page_selection(json.loads(row['config']).get('page_config'))
                    except (TypeError, ValueError):
                        selected=False
                    db.execute('UPDATE queue SET manual_selection=? WHERE seq=?',(int(selected),row['seq']))

    @contextmanager
    def mutation_guard(self):
        """Prevent new writes/claims while cleanup drains existing operations."""
        self.begin_operation()
        try:
            yield
        finally:
            self.end_operation()

    def begin_operation(self):
        """Reserve a file-operation lease before handing work to another thread."""
        with self._activity:
            if self._clearing:
                raise Conflict('正在停止任务并清除队列，请稍后重试')
            self._active_operations += 1

    def end_operation(self):
        with self._activity:
            if self._active_operations <= 0:
                raise RuntimeError('没有可释放的文件操作租约')
            self._active_operations -= 1
            self._activity.notify_all()

    def begin_clear(self):
        with self._activity:
            if self._clearing:
                raise Conflict('队列清理已在进行中')
            self._clearing = True

    def wait_for_idle(self):
        with self._activity:
            self._activity.wait_for(lambda: self._active_operations == 0)

    def end_clear(self):
        with self._activity:
            self._clearing = False
            self._activity.notify_all()

    def cleanup_job_ids(self):
        with self.db() as db:
            return [row['id'] for row in db.execute('SELECT id FROM jobs ORDER BY created_at,id')]

    def prepare_cleanup(self):
        """Persist the stop before deleting files, including across a crash."""
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            jobs = [row['id'] for row in db.execute('SELECT id FROM jobs ORDER BY created_at,id')]
            stamp = now()
            db.execute("UPDATE queue SET state='cancelled',finished_at=? WHERE state IN ('staged','queued','running')", (stamp,))
            db.execute("UPDATE jobs SET state='failed',progress=?,result='{}',phase1_path=NULL,error=?,updated_at=?",
                       ('任务已停止，正在清理文件', dump({'code': 'CLEANUP_PENDING', 'message': '清理中断时可再次清除队列'}), stamp))
            return jobs

    def delete_job(self, job):
        """Delete records only after their task directory has been removed."""
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for table in ('queue', 'revisions', 'events', 'mineru_callbacks'):
                db.execute(f'DELETE FROM {table} WHERE job_id=?', (job,))
            db.execute('DELETE FROM jobs WHERE id=?', (job,))

    def cleanup_failed(self, job, error):
        # A cancelled task must never resume or advertise a partially removed
        # workbook after a failed deletion. Retain its row so cleanup is retryable.
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE queue SET state='cancelled',finished_at=? WHERE job_id=? AND state IN ('staged','queued','running')", (now(), job))
            db.execute("UPDATE jobs SET state='failed',progress=?,result='{}',phase1_path=NULL,error=?,updated_at=? WHERE id=?",
                       ('任务已停止，文件清理失败；可再次清除', dump({'code': 'CLEANUP_FAILED', 'message': str(error)}), now(), job))

    @contextmanager
    def db(self):
        db=sqlite3.connect(str(self.path), timeout=30)
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback(); raise
        finally: db.close()

    def _event(self, db, job, rev, state, message):
        db.execute('INSERT INTO events(job_id,revision,state,message,created_at) VALUES (?,?,?,?,?)',
                   (job, rev, state, message, now()))

    def create_many(self, entries, *, staged=False):
        with self.mutation_guard(), self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for item in entries:
                stamp=now()
                manual=has_main_page_selection(item['config'].get('page_config'))
                initial_state='staged' if staged else 'queued'
                progress='待开始' if staged else '等待队列处理'
                db.execute('INSERT INTO jobs(id,filename,created_at,updated_at,state,progress,config,pdf_sha256) VALUES (?,?,?,?,?,?,?,?)',
                           (item['id'], item['filename'],stamp,stamp,initial_state,progress,dump(item['config']),item['pdf_sha256']))
                db.execute('INSERT INTO queue(job_id,revision,kind,payload,state,manual_selection,created_at) VALUES (?,1,?,?,?, ?,?)',
                           (item['id'],'initial','{}',initial_state,int(manual),stamp))
                event=('文件已加入队列，等待开始' if staged else '文件接收完成')
                self._event(db,item['id'],1,initial_state,event)

    def start_waiting(self):
        """Release uploaded tasks only after an explicit start action."""
        with self.mutation_guard(), self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            rows=list(db.execute("SELECT job_id,revision FROM queue WHERE state='staged' ORDER BY seq"))
            if not rows:
                return 0
            stamp=now()
            db.execute("UPDATE queue SET state='queued' WHERE state='staged'")
            db.execute("UPDATE jobs SET state='queued',progress='等待队列处理',updated_at=? WHERE state='staged'", (stamp,))
            for row in rows:
                self._event(db,row['job_id'],row['revision'],'queued','用户开始处理任务')
            return len(rows)

    def decode(self, row):
        if row is None: raise KeyError('任务不存在')
        item=dict(row)
        for field in ('config','result','error'):
            item[field]=json.loads(item[field]) if item[field] else None
        item['status_label']=('识别完成，结果待确认'
                              if item['state']=='review' and item['result'].get('recognition_needs_review')
                              else LABELS[item['state']])
        item['scopes']=item['result'].get('scopes',[])
        if item.get('id'):
            from src.artifact_paths import path_payload, resolve_artifact
            base = self.data / 'jobs' / item['id']
            item['result'] = path_payload(item['result'], base, relative=False)
            if item.get('phase1_path'):
                item['phase1_path'] = str(resolve_artifact(item['phase1_path'], base))
        item['download_available'] = bool(item['state'] == 'balanced'
                                          and item['requested_revision'] == item['revision']
                                          and complete_delivery(item['result']))
        return item

    def get(self, job):
        with self.db() as db: return self.decode(db.execute('SELECT * FROM jobs WHERE id=?',(job,)).fetchone())

    def list(self):
        with self.db() as db:
            jobs=[self.decode(row) for row in db.execute('SELECT * FROM jobs ORDER BY created_at DESC,id DESC')]
            waiting={row['job_id']: i+1 for i,row in enumerate(db.execute("SELECT job_id FROM queue WHERE state='queued' ORDER BY seq"))}
        for job in jobs: job['queue_position']=waiting.get(job['id'])
        return jobs

    def page(self, *, limit=50, cursor=None, query='', status='all'):
        """Keyset pagination leaves FIFO order and existing list API intact."""
        if not 1 <= limit <= 200:
            raise ValueError('每页任务数须为1至200')
        if len(query) > 180:
            raise ValueError('搜索内容过长')
        state_filters = {
            'all': None,
            'active': tuple(sorted(PROCESSING)),
            'staged': ('staged',),
            'review': ('review',),
            'failed': ('failed',),
        }
        if status not in state_filters:
            raise ValueError('无效任务状态筛选')
        conditions, parameters = [], []
        if query:
            conditions.append('instr(lower(filename || id),lower(?)) > 0')
            parameters.append(query)
        selected_states = state_filters[status]
        if selected_states:
            conditions.append('state IN (' + ','.join('?' for _ in selected_states) + ')')
            parameters.extend(selected_states)
        if cursor:
            try:
                if len(cursor) > 1024:
                    raise ValueError()
                marker = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
                if not isinstance(marker, list) or len(marker) != 2 or not all(isinstance(x, str) for x in marker):
                    raise ValueError()
            except (ValueError, UnicodeError, TypeError):
                raise ValueError('无效任务分页位置') from None
            conditions.append('(created_at,id) < (?,?)')
            parameters.extend(marker)
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        with self.db() as db:
            rows = list(db.execute('SELECT * FROM jobs' + where + ' ORDER BY created_at DESC,id DESC LIMIT ?',
                                   (*parameters, limit + 1)))
            totals = {row['state']: row['count'] for row in db.execute('SELECT state,COUNT(*) AS count FROM jobs GROUP BY state')}
            waiting = {row['job_id']: index + 1 for index, row in enumerate(
                db.execute("SELECT job_id FROM queue WHERE state='queued' ORDER BY seq"))}
        jobs = [self.decode(row) for row in rows[:limit]]
        for job in jobs:
            job['queue_position'] = waiting.get(job['id'])
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = base64.urlsafe_b64encode(dump([last['created_at'], last['id']]).encode()).decode()
        return {'jobs': jobs, 'next_cursor': next_cursor,
                'counts': {'total': sum(totals.values()), 'active': sum(totals.get(s, 0) for s in PROCESSING),
                           'staged': totals.get('staged', 0),
                           'review': totals.get('review', 0),
                           'failed': totals.get('failed', 0)}}

    def retry_failed(self):
        """Requeue eligible failed jobs without changing their saved config."""
        with self.mutation_guard(), self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = list(db.execute("SELECT * FROM jobs WHERE state='failed' ORDER BY created_at,id"))
            retried = 0
            for row in rows:
                try:
                    error = json.loads(row['error']) if row['error'] else None
                except (TypeError, ValueError):
                    error = None
                if (error or {}).get('code') in ('CLEANUP_PENDING', 'CLEANUP_FAILED'):
                    continue
                source = self.data / 'jobs' / row['id'] / 'source.pdf'
                if not source.is_file():
                    continue
                config = json.loads(row['config'])
                revision = row['requested_revision'] + 1
                stamp = now()
                db.execute("UPDATE jobs SET state='queued',progress=?,requested_revision=?,updated_at=?,error=NULL WHERE id=?",
                           ('等待重新处理', revision, stamp, row['id']))
                manual = has_main_page_selection(config.get('page_config'))
                db.execute('INSERT INTO queue(job_id,revision,kind,payload,state,manual_selection,created_at) VALUES (?,?,?,?,?,?,?)',
                           (row['id'], revision, 'retry', '{}', 'queued', int(manual), stamp))
                self._event(db, row['id'], revision, 'queued', '失败任务重新提交')
                retried += 1
            return retried

    def enqueue(self, job, base_revision, kind, payload):
        with self.mutation_guard(), self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM jobs WHERE id=?',(job,)).fetchone()
            item=self.decode(row)
            if (item.get('error') or {}).get('code') in ('CLEANUP_PENDING', 'CLEANUP_FAILED'):
                raise Conflict('该任务文件清理未完成，请再次清除队列后重新上传')
            if item['state'] in ACTIVE or item['requested_revision'] != base_revision:
                raise Conflict('任务正在处理，或页面版本已过期；请刷新后重试')
            rev=base_revision+1
            db.execute("UPDATE jobs SET state='queued',progress=?,requested_revision=?,updated_at=?,error=NULL WHERE id=?",
                       ('等待重新校验' if kind=='review' else '等待重新处理',rev,now(),job))
            effective_config=payload.get('config') or item['config']
            manual=(kind in ('initial','retry') and
                    has_main_page_selection(effective_config.get('page_config')))
            db.execute('INSERT INTO queue(job_id,revision,kind,payload,state,manual_selection,created_at) VALUES (?,?,?,?,?,?,?)',
                       (job,rev,kind,dump(payload),'queued',int(manual),now()))
            if kind=='retry' and payload.get('config'):
                db.execute('UPDATE jobs SET config=? WHERE id=?',(dump(payload['config']),job))
            self._event(db,job,rev,'queued','重校验版本已入队' if kind=='review' else '重试已入队')
            result=self.decode(db.execute('SELECT * FROM jobs WHERE id=?',(job,)).fetchone())
        return result

    def recover(self):
        # Called only while holding the OS-wide worker lock. An interrupted
        # attempt gets a new directory; partial artifacts are never published.
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            rows=list(db.execute("SELECT * FROM queue WHERE state='running'"))
            for row in rows:
                db.execute("UPDATE queue SET state='queued' WHERE seq=?",(row['seq'],))
                db.execute("UPDATE jobs SET state='queued',progress=?,updated_at=? WHERE id=?",('服务重启，等待恢复',now(),row['job_id']))
                self._event(db,row['job_id'],row['revision'],'queued','中断任务恢复入队')

    def claim(self):
        """Legacy direct claim; production workers use claim_and_reserve()."""
        with self.mutation_guard(), self.db() as db:
            return self._claim(db,include_staged=True)

    def claim_and_reserve(self, *, include_probe=True):
        """Claim a queue item while atomically reserving its cleanup lease.

        The returned task owns one active-operation reference. The worker must
        call ``end_operation`` after its OCR and serial stages have both ended.
        """
        with self._activity:
            if self._clearing:
                raise Conflict('正在停止任务并清除队列，请稍后重试')
            self._active_operations += 1
        try:
            with self.db() as db:
                task=self._claim(db,include_probe=include_probe)
        except BaseException:
            self.end_operation()
            raise
        if task is None:
            self.end_operation()
        return task

    def _claim(self, db, *, include_probe=True, include_staged=False):
        db.execute('BEGIN IMMEDIATE')
        states="('queued','staged')" if include_staged else "('queued')"
        if include_probe:
            row=db.execute(f"SELECT * FROM queue WHERE state IN {states} ORDER BY "
                           "CASE WHEN kind IN ('initial','retry') AND manual_selection=1 THEN 0 "
                           "WHEN kind NOT IN ('initial','retry') THEN 1 ELSE 2 END,seq LIMIT 1").fetchone()
        else:
            row=db.execute(f"SELECT * FROM queue WHERE state IN {states} AND "
                           "(manual_selection=1 OR kind NOT IN ('initial','retry')) ORDER BY "
                           "CASE WHEN kind IN ('initial','retry') AND manual_selection=1 THEN 0 ELSE 1 END,seq LIMIT 1").fetchone()
        if row is None: return None
        if row['state']=='staged':
            db.execute("UPDATE queue SET state='queued' WHERE seq=?",(row['seq'],))
            db.execute("UPDATE jobs SET state='queued',progress='等待队列处理',updated_at=? WHERE id=?",
                       (now(),row['job_id']))
            self._event(db,row['job_id'],row['revision'],'queued','任务被直接领取')
        db.execute("UPDATE queue SET state='running',attempt=attempt+1,started_at=? WHERE seq=?",(now(),row['seq']))
        result=dict(row)
        result['state']='running'
        result['attempt']+=1; result['payload']=json.loads(result['payload'])
        result['manual_selection']=bool(row['manual_selection'])
        return result

    def stage(self, task, state, message, phase1_path=None):
        with self.db() as db:
            db.execute('UPDATE jobs SET state=?,progress=?,updated_at=? WHERE id=?', (state,message,now(),task['job_id']))
            if phase1_path:
                path = os.path.relpath(Path(phase1_path).resolve(), self.data / 'jobs' / task['job_id'])
                db.execute('UPDATE jobs SET phase1_path=? WHERE id=?', (path, task['job_id']))
            self._event(db,task['job_id'],task['revision'],state,message)

    def finish(self, task, result, state, error=None):
        from src.artifact_paths import path_payload
        result = path_payload(result, self.data / 'jobs' / task['job_id'])
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO revisions VALUES (?,?,?,?)',(task['job_id'],task['revision'],dump(result),now()))
            db.execute('UPDATE jobs SET state=?,progress=?,revision=?,result=?,error=?,updated_at=? WHERE id=?',
                       (state,LABELS[state],task['revision'],dump(result),dump(error) if error else None,now(),task['job_id']))
            db.execute("UPDATE queue SET state='done',finished_at=? WHERE seq=?",(now(),task['seq']))
            self._event(db,task['job_id'],task['revision'],state,LABELS[state])

    def history(self, job, after_seq=0):
        with self.db() as db:
            return [dict(row) for row in db.execute('SELECT seq,revision,state,message,created_at FROM events WHERE job_id=? AND seq>? ORDER BY seq',(job,after_seq))]

    def versions(self, job):
        with self.db() as db:
            return [{'revision':r['revision'],'created_at':r['created_at'],'result':json.loads(r['result'])}
                    for r in db.execute('SELECT * FROM revisions WHERE job_id=? ORDER BY revision DESC',(job,))]
