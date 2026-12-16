from __future__ import annotations
from contextlib import asynccontextmanager
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import tempfile
from urllib.parse import urlsplit
from typing import Optional
import uuid
import zipfile

import fitz
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from src.pdf_processor import _parse_pages
from src.expectations import MAIN_KINDS, derive_expectations
from src.biff8_writer import sha256
from src.runtime_config import resolve_mineru_credential
from src.pymupdf_lock import open_document
from .config import Settings
from .store import Store, Conflict, ACTIVE
from .service import SerialWorker
from .cleanup import QueueCleaner
from .review import ReviewRequest, validate_request
from .views import detail_view, detail_content_version, DetailViewCache
from .markdown_preview import render_mineru_markdown
from .mineru_callback import CallbackInbox, CallbackError, MAX_CALLBACK_BYTES

STATIC=Path(__file__).parent/'static'

class UploadConfig(BaseModel):
    model_config=ConfigDict(extra='forbid')
    primary_scope: str='auto'
    include_parent: bool=False
    no_parent_supplement: bool=False
    no_primary_supplement: bool=False
    pages: dict[str,dict[str,str]]=Field(default_factory=dict)
    main_pages: dict[str,str]=Field(default_factory=dict)
    @model_validator(mode='before')
    @classmethod
    def migrate_legacy_config(cls, value):
        if not isinstance(value, dict):
            return value
        value = dict(value)
        # Old saved records remain loadable, but audit pages are now derived
        # exclusively from the first manual main page.
        value.pop('audit_pages', None)
        original = value.get('primary_scope', 'auto')
        if original in ('parent', 'individual', 'standalone'):
            value['primary_scope'] = 'single'
            for key in ('pages', 'main_pages'):
                groups = dict(value.get(key) or {})
                if original in groups and 'single' not in groups:
                    groups['single'] = groups[original]
                value[key] = groups
            if original == 'parent':
                value['no_primary_supplement'] = bool(value.get('no_primary_supplement') or value.get('no_parent_supplement'))
        return value

    def engine_config(self,total):
        if self.primary_scope not in ('auto','consolidated','single'): raise ValueError('未知主报表口径')
        if self.primary_scope == 'auto':
            selected={}
            group=self.main_pages.get('auto','').strip()
            if group:
                _parse_pages(group,total)
                selected['auto_main_pages']=group
            auto_statements=[]
            for kind,value in self.pages.get('auto',{}).items():
                if kind not in (*MAIN_KINDS,'cash_flow_supplement'): raise ValueError('未知报表类型')
                if value.strip():
                    _parse_pages(value,total)
                    auto_statements.append({'kind':kind,'pages':value.strip()})
            if auto_statements:
                selected['auto_statements']=auto_statements
            if self.no_primary_supplement:
                if any(item['kind'] == 'cash_flow_supplement' for item in auto_statements):
                    raise ValueError('已选择无补充资料，不能再指定其页码')
                selected['no_cash_flow_supplement_scopes']=['consolidated', 'parent', 'standalone']
            selected['require_cash_flow_supplement']=False
            return selected
        scopes=[self.primary_scope]
        if self.include_parent and self.primary_scope=='consolidated': scopes.append('parent')
        selected={}
        no_supplement_scopes=[]
        for ui_scope in scopes:
            scope='standalone' if ui_scope=='single' else ui_scope
            selected[scope]={kind:'' for kind in MAIN_KINDS}
            group=self.main_pages.get(ui_scope,'').strip()
            if group:
                _parse_pages(group,total)
                selected.setdefault('main_pages',{})[scope]=group
            for kind,value in self.pages.get(ui_scope,{}).items():
                if kind not in (*MAIN_KINDS,'cash_flow_supplement'): raise ValueError('未知报表类型')
                if value.strip():
                    _parse_pages(value,total)
                    if group and kind in MAIN_KINDS: raise ValueError('四大主表范围不能与旧的单表页码同时设置')
                    selected[scope][kind]=value.strip()
            absent=self.no_parent_supplement if scope=='parent' else self.no_primary_supplement
            if absent:
                if selected[scope].get('cash_flow_supplement'): raise ValueError('已选择无补充资料，不能再指定其页码')
                selected[scope].pop('cash_flow_supplement',None)
                no_supplement_scopes.extend(['standalone', 'parent'] if ui_scope == 'single' else [scope])
        # Blank supplement fields permit auto-detection without declaring a
        # missing supplement mandatory. Main statements remain mandatory.
        selected['require_cash_flow_supplement']=False
        selected['no_cash_flow_supplement_scopes']=no_supplement_scopes
        if self.primary_scope=='single': selected['single_scope']=True
        derive_expectations(selected)
        return selected

class MinerUKeyRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    api_key: str=Field(min_length=1,max_length=4096)


class MinerUCallbackConfigRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    uid: str=Field(max_length=128)
    public_url: str=Field(max_length=2048)


class RetryRequest(BaseModel):
    base_revision: int
    config: Optional[UploadConfig]=None


class TaskFileLeaseMiddleware:
    """Hold task files through request parsing AND the entire file response.

    A pure ASGI middleware is necessary: an HTTP call_next middleware releases
    its guard before FileResponse/StreamingResponse finishes sending the body.
    Lists and cleanup status remain readable while the cleanup gate is closed.
    """
    def __init__(self, app, store):
        self.app, self.store = app, store

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '').rstrip('/')
        needs_files = scope['type'] == 'http' and (
            (path == '/api/jobs' and scope['method'] == 'POST') or
            (path.startswith('/api/jobs/') and path not in ('/api/jobs/page', '/api/jobs/clear',
                                                              '/api/jobs/retry-failed')))
        if not needs_files:
            return await self.app(scope, receive, send)
        guard = self.store.mutation_guard()
        try:
            guard.__enter__()
        except Conflict as exc:
            return await JSONResponse({'detail': str(exc)}, 409)(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            guard.__exit__(None, None, None)


def create_app(settings=None,*,start_worker=True,worker_factory=SerialWorker):
    settings=settings or Settings.from_env()
    store=Store(settings.data)
    worker=worker_factory(settings,store)
    callback_inbox=CallbackInbox(store)
    csrf=secrets.token_urlsafe(32)
    detail_cache=DetailViewCache()
    cleaner=QueueCleaner(settings,store,worker,on_cleared=detail_cache.clear)
    @asynccontextmanager
    async def lifespan(app):
        if start_worker: worker.start()
        try: yield
        finally:
            await asyncio.to_thread(cleaner.wait)
            if start_worker: await asyncio.to_thread(worker.stop)
    app=FastAPI(title='财报OCR',version='0.5.0',lifespan=lifespan)
    app.state.store=store;app.state.worker=worker;app.state.settings=settings
    app.state.cleaner=cleaner
    app.state.callback_inbox=callback_inbox
    app.add_middleware(TaskFileLeaseMiddleware,store=store)

    @app.middleware('http')
    async def guards(request,call_next):
        callback_request=(request.method=='POST' and re.fullmatch(r'/api/mineru/callback/[0-9a-f]{48}',request.url.path))
        if settings.password and not callback_request:
            expected='Basic '+base64.b64encode((settings.username+':'+settings.password).encode()).decode()
            if not hmac.compare_digest(request.headers.get('authorization','').encode(),expected.encode()):
                return JSONResponse({'detail':'请登录'},401,headers={'WWW-Authenticate':'Basic realm="Financial Reports", charset="UTF-8"'})
        if request.method in ('POST','PUT','PATCH','DELETE') and not callback_request:
            origin=request.headers.get('origin')
            if origin and urlsplit(origin).netloc!=request.headers.get('host'):
                return JSONResponse({'detail':'请求来源不匹配'},403)
            if not hmac.compare_digest(request.headers.get('x-csrf-token',''),csrf):
                return JSONResponse({'detail':'页面会话已更新，请刷新重试'},403)
        response=await call_next(request)
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Referrer-Policy']='same-origin'
        if request.url.path.startswith('/api/'): response.headers['Cache-Control']='no-store'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'self'; frame-ancestors 'none'"
        return response

    @app.exception_handler(Conflict)
    async def conflict(request,exc): return JSONResponse({'detail':str(exc)},409)
    @app.exception_handler(KeyError)
    async def missing(request,exc): return JSONResponse({'detail':'任务不存在'},404)
    @app.exception_handler(ValueError)
    async def invalid(request,exc): return JSONResponse({'detail':str(exc)},422)

    def public(job):
        # Do not expose server paths to the task list; the detail data still
        # retains the original engine evidence objects for provenance.
        return {k:v for k,v in job.items() if k not in ('phase1_path','pdf_sha256','result')} | {
            'summary':(job['result'] or {}).get('summary',{}),
            'workbooks':[{'scope':w['scope'],'filename':Path(w['path']).name} for w in (job['result'] or {}).get('workbooks',[])],
            'export_warning_count':len((job['result'] or {}).get('export_warnings',[]))}

    @app.get('/api/session')
    def session(): return {'csrf_token':csrf,'offline':settings.offline,
                           'ocr_cache_disabled':settings.disable_ocr_cache,
                           'max_upload_mb':settings.max_upload_mb,
                           'ocr_concurrency':settings.ocr_concurrency,
                           'serial':settings.ocr_concurrency==1,
                           'calibration_serial':True}

    def mineru_config_status():
        token, source = resolve_mineru_credential(settings.root, settings.data, settings.token_file)
        return {'configured': bool(token), 'managed_by_env': source in ('env', 'dotenv')}

    @app.get('/api/config/mineru')
    def get_mineru_config(): return mineru_config_status()

    @app.get('/api/config/mineru/callback')
    def get_callback_config(): return settings.callback_config()

    @app.post('/api/config/mineru/callback')
    def save_callback_config(request: MinerUCallbackConfigRequest):
        uid, public_url = request.uid.strip(), request.public_url.strip().rstrip('/')
        if settings.mineru_uid and uid != settings.mineru_uid:
            raise HTTPException(409, 'MinerU UID 由服务器环境变量管理')
        if settings.public_url and public_url != settings.public_url.rstrip('/'):
            raise HTTPException(409, '公网地址由服务器环境变量管理')
        settings.validate_callback_config(uid, public_url)
        target=settings.callback_config_file
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=settings.data,
                                             prefix='.mineru-callback-',suffix='.tmp',delete=False) as stream:
                temporary=Path(stream.name)
                os.chmod(temporary,0o600)
                json.dump({'uid':uid,'public_url':public_url},stream,ensure_ascii=False)
                stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,target)
        except OSError:
            if temporary is not None: temporary.unlink(missing_ok=True)
            raise HTTPException(500,'无法保存 MinerU 回调配置') from None
        return settings.callback_config()

    @app.post('/api/mineru/callback/{registration}')
    async def receive_mineru_callback(registration: str, request: Request):
        if not re.fullmatch('[0-9a-f]{48}',registration):
            raise HTTPException(404,'回调任务不存在')
        if request.headers.get('content-type','').split(';')[0].strip().lower()!='application/json':
            raise HTTPException(415,'回调需要 application/json')
        body=bytearray()
        async for chunk in request.stream():
            if len(body)+len(chunk)>MAX_CALLBACK_BYTES:
                raise HTTPException(413,'回调请求过大')
            body.extend(chunk)
        try:
            envelope=json.loads(body.decode('utf-8'))
        except (UnicodeError,ValueError,RecursionError):
            raise HTTPException(422,'回调请求不是有效 UTF-8 JSON') from None
        try:
            await run_in_threadpool(callback_inbox.receive,registration,envelope)
        except CallbackError as exc:
            raise HTTPException(exc.status,str(exc)) from None
        return {'ok':True}

    @app.post('/api/config/mineru')
    def save_mineru_config(request: MinerUKeyRequest):
        if mineru_config_status()['managed_by_env']:
            raise HTTPException(409, 'MinerU API Key 由服务器环境变量管理，网页无法覆盖')
        api_key=request.api_key.strip()
        if not api_key or any(ord(char) < 33 or ord(char) > 126 or ord(char) in (34, 39, 92) for char in api_key):
            raise HTTPException(422, 'API Key 格式无效，请粘贴 MinerU 提供的密钥')
        target=settings.web_token_file
        temporary=None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent,
                                             prefix='.mineru-api-', suffix='.tmp', delete=False) as stream:
                temporary=Path(stream.name)
                os.chmod(temporary, 0o600)
                stream.write(f'token = "{api_key}"\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            os.chmod(target, 0o600)
        except OSError:
            if temporary is not None: temporary.unlink(missing_ok=True)
            raise HTTPException(500, '无法保存 MinerU API Key，请检查服务数据目录权限') from None
        return mineru_config_status()

    @app.get('/api/jobs')
    def jobs(): return [public(j) for j in store.list()]

    @app.get('/api/jobs/page')
    def jobs_page(limit:int=50,cursor:Optional[str]=None,q:str='',status:str='all'):
        page=store.page(limit=limit,cursor=cursor,query=q,status=status)
        page['jobs']=[public(j) for j in page['jobs']]
        return page

    @app.get('/api/jobs/clear')
    def clear_status(): return cleaner.status()

    @app.post('/api/jobs/clear',status_code=202)
    def clear_jobs(): return cleaner.start()

    @app.post('/api/jobs/start')
    def start_jobs():
        count=store.start_waiting()
        if count:
            worker.notify()
        return {'started_count':count}

    @app.post('/api/jobs/retry-failed')
    def retry_failed_jobs():
        count=store.retry_failed()
        if count:
            worker.notify()
        return {'retried_count':count}

    @app.post('/api/jobs',status_code=202)
    async def upload(files:list[UploadFile]=File(...),config:str=Form('{}')):
        options=UploadConfig.model_validate_json(config)
        entries=[];folders=[]
        try:
            for uploaded in files:
                name=Path((uploaded.filename or '财务报告.pdf').replace('\\','/')).name
                if not name.lower().endswith('.pdf'): raise ValueError('请上传PDF文件')
                job_id=uuid.uuid4().hex
                folder=settings.data/'jobs'/job_id;folder.mkdir(parents=True);folders.append(folder)
                target=folder/'source.pdf';size=0
                with target.open('xb') as output:
                    while chunk:=await uploaded.read(1024*1024):
                        size+=len(chunk)
                        if (settings.max_upload_mb is not None
                                and size>settings.max_upload_mb*1024*1024):
                            raise HTTPException(413,'PDF超过上传大小限制')
                        output.write(chunk)
                def check():
                    try:
                        with open_document(target) as pdf:
                            if not pdf.is_pdf or pdf.needs_pass or not len(pdf): raise ValueError('PDF无有效页面或已加密')
                            return options.engine_config(len(pdf))
                    except fitz.FileDataError: raise ValueError('文件不是可解析PDF') from None
                page_config=await run_in_threadpool(check)
                entries.append({'id':job_id,'filename':name,'pdf_sha256':await run_in_threadpool(sha256,target),
                                'config':{'ui':options.model_dump(),'page_config':page_config}})
            # New uploads stay staged until the user presses “开始任务”.
            store.create_many(entries,staged=True)
            return [public(store.get(e['id'])) for e in entries]
        except BaseException:
            for folder in folders: shutil.rmtree(folder,ignore_errors=True)
            raise
        finally:
            for f in files: await f.close()

    @app.get('/api/jobs/{job_id}')
    def detail(job_id:str):
        job=store.get(job_id)
        version=detail_content_version(job,settings)
        view=dict(detail_cache.get(job,settings,version))
        view['job']=public(job);view['events']=store.history(job_id)
        view['event_cursor']=view['events'][-1]['seq'] if view['events'] else 0
        view['content_version']=version
        view['versions']=[{'revision':r['revision'],'created_at':r['created_at'],
                           'all_balanced':r['result'].get('summary',{}).get('all_balanced'),
                           'workbook_count':len(r['result'].get('workbooks',[]))} for r in store.versions(job_id)]
        return view

    @app.get('/api/jobs/{job_id}/state')
    def detail_state(job_id:str,after_event:int=0):
        if after_event<0: raise ValueError('无效事件位置')
        job=store.get(job_id)
        events=store.history(job_id,after_event)
        return {'job':public(job),'content_version':detail_content_version(job,settings),
                'events':events,'event_cursor':events[-1]['seq'] if events else after_event}

    @app.post('/api/jobs/{job_id}/revalidate',status_code=202)
    def revalidate(job_id:str,payload:ReviewRequest):
        job=store.get(job_id)
        if not job.get('phase1_path') or not (Path(job['phase1_path'])/'financial_report.json').is_file():
            raise Conflict('尚无可校准数据，请先完成 OCR')
        view=detail_view(job,settings)
        validated=validate_request(payload,view)
        result=store.enqueue(job_id,payload.base_revision,'review',validated);worker.notify()
        return public(result)

    @app.post('/api/jobs/{job_id}/retry',status_code=202)
    def retry(job_id:str,payload:RetryRequest):
        job=store.get(job_id)
        if (job.get('error') or {}).get('code') in ('CLEANUP_PENDING', 'CLEANUP_FAILED'):
            raise Conflict('该任务文件清理未完成，请再次清除队列后重新上传')
        # Configuration is published in the same transaction as enqueue.
        if payload.config is not None:
            with open_document(settings.data/'jobs'/job_id/'source.pdf') as pdf:
                config={'ui':payload.config.model_dump(),'page_config':payload.config.engine_config(len(pdf))}
        else: config=job['config']
        result=store.enqueue(job_id,payload.base_revision,'retry',{'config':config});worker.notify()
        return public(result)

    @app.get('/api/jobs/{job_id}/source.pdf')
    def original(job_id:str):
        job=store.get(job_id);path=settings.data/'jobs'/job_id/'source.pdf'
        if not path.is_file() or not os.access(path, os.R_OK): raise HTTPException(404,'原 PDF 已清除、不存在或不可读')
        if (settings.data/'jobs'/job_id).resolve() not in path.resolve().parents:
            raise HTTPException(409, '原 PDF 路径不属于此任务')
        return FileResponse(path,media_type='application/pdf',filename=job['filename'],content_disposition_type='inline')

    def initial_markdown_file(job_id:str):
        job=store.get(job_id)
        phase1=Path((job.get('result') or {}).get('phase1') or job.get('phase1_path') or '')
        summary_path=phase1/'run_summary.json'
        if not summary_path.is_file(): raise HTTPException(404,'尚无 MinerU 初始识别结果')
        try:
            summary=json.loads(summary_path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise HTTPException(409,'MinerU 初始识别记录无法读取') from None
        markdown=summary.get('initial_markdown_path') or summary.get('markdown_path')
        if not markdown: raise HTTPException(404,'任务未保存 MinerU Markdown 路径')
        from src.artifact_paths import resolve_artifact
        path=resolve_artifact(markdown, phase1)
        task_root=(settings.data/'jobs'/job_id).resolve()
        if path.suffix.lower()!='.md' or task_root not in path.parents:
            raise HTTPException(409,'MinerU Markdown 路径不属于此任务')
        if not path.is_file(): raise HTTPException(404,'MinerU 初始识别结果已清除或不存在')
        return path, job

    @app.get('/api/jobs/{job_id}/source.md')
    def initial_markdown(job_id:str):
        path, _ = initial_markdown_file(job_id)
        return FileResponse(path, media_type='text/markdown; charset=utf-8',
            filename='mineru-initial.md', content_disposition_type='inline',
            headers={'X-Content-Type-Options':'nosniff'})

    @app.get('/api/jobs/{job_id}/source.md/preview')
    def initial_markdown_preview(job_id:str):
        path, job = initial_markdown_file(job_id)
        if path.stat().st_size > 16 * 1024 * 1024:
            raise HTTPException(413,'Markdown 文件过大，请打开原始 Markdown 文件查看')
        try:
            markdown_text=path.read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            raise HTTPException(409,'MinerU Markdown 文件无法读取') from None
        page = render_mineru_markdown(markdown_text, title=job['filename'], job_id=job_id)
        return HTMLResponse(page, headers={'X-Content-Type-Options':'nosniff',
                                           'Cache-Control':'no-store'})

    @app.get('/api/jobs/{job_id}/download')
    def download(job_id:str,scope:Optional[str]=None):
        job=store.get(job_id)
        if job['state'] != 'balanced' or not job['download_available']:
            raise Conflict('当前任务尚未全部完成：所有口径均配平、导出并通过核验后才能下载结果')
        books=job['result']['workbooks']
        if scope:
            books=[w for w in books if w['scope']==scope]
            if not books: raise HTTPException(404,'此口径没有输出文件')
        root=(settings.data/'jobs'/job_id).resolve()
        for w in books:
            p=Path(w['path']).resolve()
            if root not in p.parents or not p.is_file() or not os.access(p, os.R_OK):
                raise HTTPException(409,'输出文件不存在、不可读或不属于此任务')
        if len(books)==1:
            path=Path(books[0]['path']);return FileResponse(path,media_type='application/vnd.ms-excel',filename=path.name)
        archive=root/'revisions'/f"download_{job['revision']:04d}.zip"
        # Concurrent requests use separate staging files and atomic replacement.
        fd,temp=tempfile.mkstemp(prefix='.download-',dir=archive.parent);os.close(fd)
        try:
            with zipfile.ZipFile(temp,'w',zipfile.ZIP_DEFLATED) as z:
                for w in books: z.write(w['path'],Path(w['path']).name)
                z.writestr('诊断说明.json',json.dumps({'summary':job['result'].get('summary'),
                    'export_warnings':job['result'].get('export_warnings')},ensure_ascii=False,indent=2))
            os.replace(temp,archive)
        finally:
            if Path(temp).exists(): Path(temp).unlink()
        return FileResponse(archive,media_type='application/zip',filename=Path(job['filename']).stem+'_报表.zip')

    @app.get('/health')
    def health(): return {'status':'ok','queue':'manual_pages_first_parallel_ocr_serial_calibration',
                          'ocr_concurrency':settings.ocr_concurrency,
                          'worker_alive':bool(worker.thread and worker.thread.is_alive())}

    @app.get('/')
    @app.get('/jobs/{job_id}')
    def index(job_id:Optional[str]=None): return FileResponse(STATIC/'index.html')
    app.mount('/static',StaticFiles(directory=STATIC),name='static')
    return app
