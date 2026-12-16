"""One process-locked scheduler prioritizes known pages and serializes calibration/export."""
import json
import logging
import re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
import threading

from scripts.self_evolve import evaluate_report
from src.pipeline import run_pipeline
from src.pdf_processor import PDFSelectionError, has_main_page_selection
from src.expectations import MAIN_KINDS, derive_expectations
from src.runtime_config import resolve_mineru_credential
from src.biff8_writer import sha256
from src.cancellation import TaskCancelled, cancellation_scope, check_cancelled
from src.file_lock import FileLock, FileLockTimeout
from src.xls_adapter import regenerate_reports
from .review import build_review
from .store import Conflict, Store, complete_delivery
from .mineru_callback import CallbackInbox
from .views import read

log=logging.getLogger(__name__)


def _friendly_exception_message(exc):
    """Return a safe Chinese task message without exposing Python internals."""
    message = str(exc or '').strip()
    # Some adapters wrap a useful Chinese explanation in an exception name,
    # such as ``ValueError: ...``.  Keep the explanation but remove that
    # implementation detail before it reaches the task card.
    message = re.sub(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\s*[:：]\s*", "", message).strip()
    if any('\u3400' <= char <= '\u9fff' for char in message):
        return message
    name = type(exc).__name__
    if name in ('MinerUError', 'ConnectionError', 'ProxyError', 'SSLError'):
        return '连接 MinerU 识别服务失败，请点击“重新提交”继续处理（无需重新填页码）'
    if name in ('Timeout', 'TimeoutError'):
        return '等待识别服务结果超时，点击“重新提交”即可继续处理'
    if name == 'PDFSelectionError':
        return '所选页码无法整理出完整报表，请核对原 PDF 页码后重新识别'
    if name in ('ValueError', 'KeyError', 'TypeError', 'AttributeError'):
        return '报表数据格式无法确认，请对照原 PDF 核对后重新识别'
    if name in ('TaskCancelled', 'CancelledError'):
        return '任务已停止，可从任务列表重新提交'
    return '处理这份报告时发生异常，请查看处理记录或重新提交'


class SerialWorker:
    def __init__(self,settings,store,*,pipeline=run_pipeline,evaluator=evaluate_report,exporter=regenerate_reports):
        self.settings,self.store=settings,store
        self.pipeline,self.evaluator,self.exporter=pipeline,evaluator,exporter
        self.stop_event=threading.Event(); self.wakeup=threading.Event()
        self.cancel_event=threading.Event()
        self.selection_lock=threading.Lock()
        self.thread=None; self.lock_file=None

    def start(self):
        self.lock_file=FileLock(self.settings.data/'worker.lock')
        try: self.lock_file.acquire()
        except FileLockTimeout:
            self.lock_file=None
            raise RuntimeError('该数据目录已有串行Worker；请以 --workers 1 启动单个服务') from None
        try:
            self.store.recover()
            self.thread=threading.Thread(target=self.loop,name='financial-queue-worker',daemon=False)
            self.thread.start()
        except BaseException:
            self.lock_file.release(); self.lock_file=None
            raise

    def stop(self):
        self.stop_event.set();self.wakeup.set()
        if self.thread: self.thread.join()  # Graceful shutdown finishes the current item.
        if self.lock_file:
            self.lock_file.release();self.lock_file=None

    def notify(self): self.wakeup.set()

    def cancel_current(self):
        self.cancel_event.set()
        self.wakeup.set()

    def reset_cancellation(self):
        self.cancel_event.clear()
        self.wakeup.set()

    def loop(self):
        concurrency=int(getattr(self.settings,'ocr_concurrency',1))
        pending=[]
        with ThreadPoolExecutor(max_workers=concurrency,thread_name_prefix='financial-ocr') as pool:
            try:
                while True:
                    while (not self.stop_event.is_set() and not self.cancel_event.is_set()
                           and len(pending)<concurrency):
                        task=None;leased=False
                        try:
                            # Claim plus lease reservation are atomic with cleanup's
                            # admission gate, including the gap before pool submit.
                            if hasattr(self.store,'claim_and_reserve'):
                                # Keep every automatic probe behind the selected
                                # page tasks until their MinerU submission begins.
                                wait_for_manual_submission=any(
                                    item[0].get('manual_selection') and item[3] is not None and not item[3].is_set()
                                    for item in pending)
                                try:
                                    task=self.store.claim_and_reserve(include_probe=not wait_for_manual_submission)
                                except TypeError:  # Compatibility for injected stores.
                                    task=self.store.claim_and_reserve()
                                leased=task is not None
                            else:  # Compatibility for small injected test stores.
                                with self.store.mutation_guard():
                                    task=self.store.claim()
                                    if task:
                                        self.store.begin_operation();leased=True
                        except Conflict:
                            task=None
                        if task is None: break
                        if leased and task['kind'] in ('initial','retry'):
                            selection_ready=threading.Event() if task.get('manual_selection') else None
                            try:
                                future=pool.submit(self._prepare_ocr,task,selection_ready=selection_ready)
                            except BaseException:
                                self.store.end_operation()
                                raise
                        else:
                            future=None;selection_ready=None
                        pending.append((task,future,leased,selection_ready))

                    if pending:
                        if self.cancel_event.is_set():
                            for _,future,_,_ in pending:
                                if future is not None: future.cancel()
                            ready=next((i for i,(_,future,_,_) in enumerate(pending)
                                        if future is None or future.done()),None)
                            if ready is None:
                                futures=[future for _,future,_,_ in pending if future is not None]
                                if futures: wait(futures,timeout=.2,return_when=FIRST_COMPLETED)
                                continue
                        else:
                            # Consume whichever OCR result finishes first. FIFO
                            # waiting here would let one slow PDF block every
                            # already-completed report from serial calibration.
                            ready=next((i for i,(_,future,_,_) in enumerate(pending)
                                        if future is None or future.done()),None)
                            if ready is None:
                                futures=[future for _,future,_,_ in pending if future is not None]
                                if futures: wait(futures,timeout=.2,return_when=FIRST_COMPLETED)
                                continue
                        task,future,leased,_=pending.pop(ready)
                        prepared=None
                        cancelled=False
                        try:
                            if future is not None:
                                try:
                                    prepared=future.result()
                                except TaskCancelled:
                                    cancelled=True
                                except Exception as exc:
                                    prepared={'attempt':str(self._attempt_path(task)),'error':exc}
                            if not cancelled and not self.cancel_event.is_set():
                                self.execute(task,prepared=prepared)
                        finally:
                            if leased:
                                self.store.end_operation()
                        continue

                    if self.cancel_event.is_set():
                        # Queue cleanup owns the admission gate until all task file
                        # leases drain. Stay alive and resume only after it reopens.
                        self.wakeup.wait(.5);self.wakeup.clear()
                        continue
                    if self.stop_event.is_set():
                        break
                    self.wakeup.wait(.5);self.wakeup.clear()
            finally:
                # If scheduler/serial code raises unexpectedly, queued futures
                # still own cleanup leases. Join them before releasing every lease.
                while pending:
                    _,future,leased,_=pending.pop(0)
                    if future is not None:
                        future.cancel()
                        try:
                            future.result()
                        except BaseException:
                            pass
                    if leased:
                        self.store.end_operation()

    def _attempt_path(self,task):
        return self.settings.data/'jobs'/task['job_id']/'revisions'/f"{task['revision']:04d}"/f"attempt_{task['attempt']:03d}"

    def _prepare_ocr(self,task,*,selection_ready=None):
        """Run only stage one; calibration and export stay on the queue thread."""
        settings=self.settings
        attempt=self._attempt_path(task)
        try:
            with cancellation_scope(self.cancel_event):
                check_cancelled()
                job=self.store.get(task['job_id'])
                base=settings.data/'jobs'/job['id']
                attempt.mkdir(parents=True,exist_ok=False)
                check_cancelled()
                phase1=attempt/'phase1'
                page_config=job['config']['page_config']
                if has_main_page_selection(page_config):
                    progress='正在按填写的主表页码切页并提交 MinerU'
                else:
                    progress='未填写主表页码范围：整本 PDF 直接提交 MinerU'
                if settings.disable_ocr_cache:
                    progress += '（禁用历史 OCR 缓存）'
                self.store.stage(task,'ocr',progress,phase1)
                def report_progress(message):
                    check_cancelled()
                    self.store.stage(task,'ocr',message)
                probe=None
                mineru_cache=(attempt/'mineru-cache' if settings.disable_ocr_cache else base/'cache'/'mineru')
                token, _ = resolve_mineru_credential(settings.root, settings.data, settings.token_file)
                callback_config=settings.callback_config()
                callback=CallbackInbox(self.store).channel(task['job_id'],uid=callback_config['uid'],
                                                          public_url=callback_config['public_url'])
                def mark_submission_started():
                    self.store.stage(task,'ocr','本机页码选择已完成，开始检查 MinerU 缓存与任务状态')
                    if selection_ready is not None:
                        selection_ready.set()
                        self.wakeup.set()
                summary=self.pipeline(base/'source.pdf',phase1,page_config=page_config,
                                      cache_dir=mineru_cache,
                                      token=token,
                                      timeout=settings.timeout,
                                      offline=settings.offline,probe=probe,
                                      selection_lock=self.selection_lock,
                                      on_ocr_started=mark_submission_started,progress=report_progress,
                                      callback=callback,callback_fallback_interval=settings.callback_fallback_interval)
                check_cancelled()
                return {'attempt':str(attempt),'phase1':phase1,'summary':summary}
        except TaskCancelled:
            raise
        except Exception as exc:
            return {'attempt':str(attempt),'error':exc}

    def execute(self,task,prepared=None):
        try:
            with self.store.mutation_guard(), cancellation_scope(self.cancel_event):
                if prepared is None and task['kind'] in ('initial','retry'):
                    prepared=self._prepare_ocr(task)
                self._execute(task,prepared=prepared)
        except Conflict:
            # Cleanup closed admission after this task had been claimed. Its
            # durable cleanup transaction will cancel the queue row.
            return
        except TaskCancelled:
            log.info('Task stopped for queue cleanup: %s', task['job_id'])

    def _execute(self,task,prepared=None):
        settings=self.settings
        job=self.store.get(task['job_id'])
        base=settings.data/'jobs'/job['id']
        attempt=base/'revisions'/f"{task['revision']:04d}"/f"attempt_{task['attempt']:03d}"
        result={'attempt':str(attempt),'workbooks':[],'scopes':[],'export_warnings':[]}
        try:
            check_cancelled()
            if prepared is None:
                attempt.mkdir(parents=True,exist_ok=False)
                check_cancelled()
            elif prepared.get('error'):
                raise prepared['error']
            if task['kind'] in ('initial','retry'):
                phase1=Path(prepared['phase1'])
                summary=prepared['summary']
                if not summary['phase1_structure_pass']:
                    result['structural_blockers']=summary.get('structural_blockers',[])
                    result['missing_tables']=summary.get('missing_tables',{})
                    result['needs_page_input']=any(kind in MAIN_KINDS for kinds in result['missing_tables'].values() for kind in kinds)
                    result['needs_scope_confirmation']=('unknown' in summary.get('coverage',{})
                        or any(item.get('code') == 'EXPECTED_SCOPE_UNRESOLVED'
                               for item in result['structural_blockers']))
                    result['phase1']=str(phase1)
                    recognized_tables=(summary.get('statement_count',0)>0
                                       or summary.get('retained_table_count',0)>0
                                       or summary.get('recognition_pass',False)
                                       or any(summary.get('coverage',{}).values()))
                    if recognized_tables:
                        result['recognition_needs_review']=True
                        if not summary.get('statement_count') and not any(summary.get('coverage', {}).values()):
                            self.store.finish(task,result,'review')
                            return
                    else:
                        message=('；'.join(d.get('message','') for d in result['structural_blockers'])
                                 or '未提取到可校准表格')
                        message+='；请对照原 PDF 补填“四大主表页码”后重新识别'
                        self.store.finish(task,result,'failed',{'code':'STRUCTURE_REJECTED','message':message})
                        return
                result['export_warnings'].extend(summary.get('supplement_warnings',[]))
                ledger=None
            else:
                phase1=Path(job['phase1_path'])
                self.store.stage(task,'reconciling','正在应用当前版本的用户修改')
                previous=job['result']
                effective={v['cell_id']:v for v in read(Path(previous['phase2'])/'effective_values.json',[])} if previous.get('phase2') else {}
                ledger=build_review(phase1/'financial_report.json',previous.get('ledger'),task['payload'],attempt/'review',settings.rules,effective)
            check_cancelled()
            result['ledger']=str(ledger) if ledger else None
            result['phase1']=str(phase1)
            phase2=attempt/'phase2';result['phase2']=str(phase2)
            self.store.stage(task,'reconciling','正在进行报表金额核对和数字修复')
            payload=self.evaluator(phase1/'financial_report.json',settings.rules,output=phase2,source_review=ledger)
            check_cancelled()
            result['summary']=payload['summary']
            # A revalidation supersedes stale phase-one structural decisions.
            result['structural_blockers'] = [{**item, 'severity': 'blocking'} for item in payload.get('diagnostics', [])
                if item.get('rule_id', '').startswith('input.')
                and item.get('status') not in ('warning', 'balanced', 'not_applicable')]
            if not result['structural_blockers']:
                result.pop('recognition_needs_review', None)
            counts=payload['summary'].get('status_counts',{})
            self.store.stage(task,'reconciling',
                f"报告期校准完成：{counts.get('balanced',0)} / {payload['summary'].get('equation_count',0)} 条勾稽已平，"
                f"自动修复 {payload['summary'].get('automatic_repair_count',0)} 处")
            if payload['summary'].get('admission_rejected'):
                self.store.finish(task,result,'review')
                return
            report=read(phase2/'financial_report.json',None) or read(phase1/'financial_report.json',{})
            result['scopes']=sorted({s['scope'] for s in report.get('logical_statements',[])})
            # Build mapping diagnostics even while arithmetic needs review. The
            # exporter itself never writes an unbalanced scope's workbook.
            self.store.stage(task,'exporting','正在生成并独立校验最新 XLS')
            phase3=attempt/'phase3';result['phase3']=str(phase3)
            try:
                exported=self.exporter(phase2,phase3,template=settings.template,
                                       mapping_path=settings.rules/'cas_mapping.json',rules_dir=settings.rules,
                                       task_name=Path(job['filename']).stem)
                check_cancelled()
                result['export']=exported;result['workbooks']=exported['workbooks']
                result['export_warnings'].extend(exported.get('blockers',[]))
                for p in sorted(phase3.glob('*/mapping_plan.json')):
                    plan=read(p,{})
                    result['export_warnings'].extend({**d,'scope':plan['scope']} for d in plan['diagnostics'] if d['severity']!='info')
            except ValueError as exc:
                issues = getattr(exc, 'diagnostics', [])
                if not issues:
                    from src.export_diagnostics import current_sources, export_issue
                    message = _friendly_exception_message(exc)
                    if not any('一' <= char <= '鿿' for char in message):
                        message = 'Excel 导出资料或模板未通过核验，请核对原报表；结果尚未发布'
                    code = getattr(exc, 'code', 'EXPORT_BLOCKED')
                    sources = []
                    if code != 'PERIOD_MISSING':
                        from src.schema import FinancialReport
                        try:
                            sources = current_sources(FinancialReport.model_validate(report))
                        except ValueError:
                            pass
                    issues = [export_issue(code, message, sources=sources)]
                result['export_warnings'].extend(issues)
            check_cancelled()
            # The exporter may retain one ready scope internally, but the UI
            # must not publish a partial task or an unverified workbook.
            from src.export_diagnostics import deduplicate_issues
            result['export_warnings'] = deduplicate_issues(result['export_warnings'])
            complete = complete_delivery(result)
            self.store.finish(task,result,'balanced' if complete else 'review')
        except Exception as exc:
            # Engine errors do not contain credentials; never log the token or request headers.
            log.exception('Task failed: %s revision %s',job['id'],task['revision'])
            check_cancelled()
            if isinstance(exc, PDFSelectionError):
                result['needs_page_input']=True
                expected=derive_expectations(job['config']['page_config'])
                result['missing_tables']={scope:list(MAIN_KINDS) for scope in expected['expected_scopes']}
            if attempt.is_dir():
                (attempt/'failure.json').write_text(json.dumps({'type':type(exc).__name__,'message':str(exc)},ensure_ascii=False,indent=2))
            self.store.finish(task,result,'failed',{'code':getattr(exc,'code',type(exc).__name__),
                                                   'message':_friendly_exception_message(exc)})
