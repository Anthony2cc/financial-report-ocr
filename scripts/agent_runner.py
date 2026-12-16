"""JSON-only CLI for OCR, independent XLS verification and revisioned review."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from src.file_lock import FileLock, FileLockTimeout
from src.runtime_config import resolve_mineru_credential

SCHEMA = 'financial_ocr.agent.v1'
MAX_OVERLAY_RETRIES = 3
MAX_PAGE_RETRIES = 2
RULE_FILES = ('accounting_rules.json', 'cas_mapping.json', 'glyph_rules.json',
              'digit_transposition_rules.json', 'subject_sequences.json')


class AgentError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class AgentParser(argparse.ArgumentParser):
    def error(self, message):
        raise AgentError('INVALID_ARGUMENTS', '请检查命令参数')


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=str, separators=(',', ':'))


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(_json(value) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def _absolute(value):
    return Path(value).expanduser().resolve()


def _error(exc, root):
    message = str(exc)
    if hasattr(exc, 'errors') and callable(exc.errors):
        message = '；'.join(item['msg'] for item in exc.errors()[:3])
    try:
        token, _ = resolve_mineru_credential(root)
    except Exception:
        return {'code': 'CREDENTIAL_CONFIG_ERROR', 'message': '凭据配置无法读取，错误详情已隐藏。'}
    if token:
        message = message.replace(token, '[已隐藏]')
    code = 'JOB_BUSY' if isinstance(exc, FileLockTimeout) else getattr(exc, 'code', None)
    return {'code': str(code or type(exc).__name__), 'message': message[:500]}


def _check(args, root):
    from bootstrap import _check_imports, ensure_venv, venv_python
    python = venv_python(root)
    if args.setup:
        python = ensure_venv(root, install=not args.no_install, extras='web')
        if Path(sys.prefix).resolve() != (root / '.venv').resolve():
            result = subprocess.run([str(python), '-X', 'utf8', '-m', 'scripts.agent_runner', 'check'],
                                    cwd=root, stdout=subprocess.PIPE, encoding='utf-8')
            return json.loads(result.stdout)
    try:
        healthy = python.is_file() and _check_imports(python, 'web')
    except RuntimeError:
        healthy = False
    template = root / '报表模板.xls'
    digest = _sha256(template) if template.is_file() else None
    count, matches = 0, False
    try:
        from src.biff8_writer import TEMPLATE_SHA256, formula_map, records, workbook_stream
        matches = digest == TEMPLATE_SHA256
        if digest:
            count = len(formula_map(records(workbook_stream(template)[1])))
    except Exception:
        logging.warning('模板无法读取，请检查依赖和官方模板。')
    problems = []
    for filename in RULE_FILES:
        try:
            _read(root / 'rules' / filename)
        except (OSError, ValueError):
            problems.append(filename)
    token, source = resolve_mineru_credential(root)
    ok = healthy and matches and count == 26 and not problems
    return {'status': 'ok' if ok else 'review', 'ok': ok, 'app_root': str(root),
            'python': sys.version.split()[0],
            'venv': {'path': str(python), 'exists': python.is_file(), 'healthy': healthy},
            'template': {'exists': digest is not None, 'sha256': digest, 'sha256_ok': matches,
                         'formula_count': count, 'formula_complete': count == 26},
            'rules': {'ok': not problems, 'issues': problems},
            'mineru': {'configured': bool(token), 'source': source}}


def _job(root, job_id):
    if not re.fullmatch(r'[0-9a-f]{32}', job_id):
        raise AgentError('INVALID_JOB_ID', '无效 job_id')
    job = root / 'output' / 'agent' / 'jobs' / job_id
    if not (job / 'manifest.json').is_file():
        raise AgentError('JOB_NOT_FOUND', '任务不存在')
    return job


def _manifest(job):
    manifest = _read(job / 'manifest.json')
    if manifest.get('job_id') != job.name:
        raise AgentError('MANIFEST_INVALID', '任务清单与任务编号不一致')
    source = job / 'source.pdf'
    if not source.is_file() or _sha256(source) != manifest.get('source_sha256'):
        raise AgentError('SOURCE_INTEGRITY_FAILED', '原始 PDF 完整性校验失败')
    return manifest


def _generation(job, manifest):
    return job / 'phase1' / f"gen_{manifest['generation']:03d}"


def _revision(job, manifest):
    return job / 'revisions' / f"{manifest['revision']:04d}"


def _snapshot(job, manifest):
    phase1 = _generation(job, manifest)
    report = phase1 / 'financial_report.json'
    history = manifest.get('phase1_generations') or []
    if (not history or history[-1].get('generation') != manifest['generation']
            or history[-1].get('sha256') != manifest.get('phase1_sha256')
            or not report.is_file() or _sha256(report) != manifest.get('phase1_sha256')):
        raise AgentError('PHASE1_INTEGRITY_FAILED', '阶段一 financial_report.json 完整性校验失败')
    return phase1


def _engine_config(value, total):
    from webapp.app import UploadConfig
    from src.pdf_processor import _parse_pages
    config = UploadConfig() if value is None else UploadConfig.model_validate(value)
    engine = config.engine_config(total)
    for group in [config.main_pages, *config.pages.values()]:
        for field, pages in group.items():
            if pages.strip():
                group[field] = ','.join(map(str, _parse_pages(pages, total)))
    canonical = config.engine_config(total)
    if 'auto_statements' in canonical:
        canonical['auto_statements'].sort(key=lambda item: item['kind'])
    return engine, canonical


def _recognize(job, manifest, root, offline):
    from src.pipeline import run_pipeline
    phase1 = _generation(job, manifest)
    token = None if offline else resolve_mineru_credential(root)[0]
    def progress(message):
        logging.info('%s', message.replace(token, '[已隐藏]') if token else message)
    run_pipeline(job / 'source.pdf', phase1, page_config=manifest['page_config'], token=token,
                 cache_dir=root / 'cache' / 'mineru', offline=offline, progress=progress)
    manifest['phase1_sha256'] = _sha256(phase1 / 'financial_report.json')
    manifest['current_phase1'] = str(phase1)
    manifest['phase1_generations'].append({'generation': manifest['generation'], 'path': str(phase1),
                                           'sha256': manifest['phase1_sha256']})


def _issue(item):
    metadata = item.get('metadata') or {}
    comparison = item.get('comparison') or {}
    sources = list(item.get('suspect_details') or []) + list(item.get('sources') or [])
    if item.get('source'):
        sources.append(item['source'])
    cell_sources = item.get('cell_sources') or []
    sources.extend(cell_sources.values() if isinstance(cell_sources, dict) else cell_sources)
    sources = [source for source in sources if isinstance(source, dict)]
    cells = [source['cell_id'] for source in sources if source.get('cell_id')]
    cells.extend(item.get('suspect_cells') or [])
    cells.extend(comparison.get('source_cell_ids') or [])
    cells.extend(comparison.get('contributing_source_cell_ids') or [])
    pages = set(item.get('original_pdf_pages') or item.get('pages') or metadata.get('original_pdf_pages') or [])
    for source in sources:
        page = source.get('original_pdf_page_no') or source.get('page') or (source.get('source') or {}).get('original_pdf_page_no')
        if page:
            pages.add(page)
    code = item.get('code') or item.get('rule_id') or 'REVIEW_REQUIRED'
    action = '请核实原 PDF 的页码和口径' if code.startswith('input.') else '请对照原 PDF 核实金额、科目和单位'
    issue = {'code': code, 'scope': item.get('scope') or metadata.get('scope'),
             'kind': item.get('kind') or item.get('statement_kind') or metadata.get('kind'),
             'pages': sorted(pages), 'suspect_cells': list(dict.fromkeys(cells)),
             'expected_yuan': item.get('expected_value', comparison.get('source_yuan', comparison.get('target_yuan'))),
             'actual_yuan': item.get('actual_value', comparison.get('computed_yuan')),
             'difference_yuan': item.get('diff_amount', item.get('difference_yuan', comparison.get('difference_yuan'))),
             'next_action': item.get('next_action') or action,
             'message': (item.get('reason') if str(code).startswith('input.') and item.get('reason')
                         else item.get('description') or item.get('message') or '')[:300]}
    issue['issue_id'] = hashlib.sha256(_json(issue).encode()).hexdigest()[:16]
    return issue


def _public_issue(issue):
    result = {key: value for key, value in issue.items() if key != 'suspect_cells'}
    if result.get('code') == 'PERIOD_MISSING':
        result['message'] = '当前报告期金额列未确认，请核实原 PDF 页码和期间。'
        result['expected_yuan'] = None
        result['actual_yuan'] = None
        result['difference_yuan'] = None
    return result


def _zero(comparison):
    try:
        return Decimal(str(comparison.get('difference_yuan'))) == Decimal('0')
    except InvalidOperation:
        return False


def _validate_book(template, book):
    from src.xls_validation import validate_workbook
    path = Path(book['path'])
    problems = []
    try:
        validation = validate_workbook(template, path, _read(path.parent / 'mapping_plan.json'))
    except Exception:
        validation = {}
    comparisons = validation.get('formula_comparisons', [])
    disclosed = [item for item in comparisons if item.get('source_yuan') is not None]
    supplements = validation.get('supplement_checks', [])
    for group, code in ((disclosed, 'FORMULA_NOT_EXACT'), (supplements, 'SUPPLEMENT_NOT_EXACT')):
        for item in group:
            if not _zero(item):
                problems.append({'code': code, 'scope': book['scope'], 'comparison': item,
                                 'message': '独立回读与原表存在非零差额，请核实原表。'})
    digest = validation.get('output_sha256')
    integrity = (validation.get('integrity_pass') is True and validation.get('formula_tokens_preserved') is True
                 and validation.get('formula_count') == len(comparisons) == 26 and validation.get('errors') == []
                 and validation.get('formula_mismatches') == [] and isinstance(validation.get('supplement_checks'), list)
                 and digest and digest == _sha256(path) == book.get('sha256'))
    if not integrity:
        problems.append({'code': 'XLS_INTEGRITY_FAILED', 'scope': book.get('scope'),
                         'message': '独立回读未能确认工作簿完整性或 26 个模板公式。'})
    result = {'scope': book['scope'], 'sha256': digest, 'formula_total': 26,
              'formula_disclosed': len(disclosed), 'formula_exact_zero': sum(map(_zero, disclosed)),
              'formula_not_disclosed': len(comparisons) - len(disclosed),
              'supplement_total': len(supplements), 'supplement_exact_zero': sum(map(_zero, supplements)),
              'integrity_pass': validation.get('integrity_pass') is True,
              'formula_tokens_preserved': validation.get('formula_tokens_preserved') is True}
    return result, problems


def _formula_counts(books):
    counts = {'formula_total': 26}
    for key in ('formula_disclosed', 'formula_exact_zero', 'formula_not_disclosed'):
        counts[key] = books[0][key] if len(books) == 1 else {book['scope']: book[key] for book in books}
    return counts


def _gate(root, evaluated, exported):
    from src.biff8_writer import TEMPLATE_SHA256
    from webapp.store import complete_delivery
    template = root / '报表模板.xls'
    official = template.is_file() and _sha256(template) == TEMPLATE_SHA256
    summary = evaluated['summary']
    scopes = set(summary.get('scopes', {}))
    scopes.update(evaluated.get('input_registration', {}).get('admission', {}).get('expected_scopes') or [])
    blocking = [item for item in evaluated.get('diagnostics', []) if item.get('status') != 'warning'
                and item.get('severity') != 'warning']
    books = exported.get('workbooks', [])
    complete = scopes == set(summary.get('scopes', {})) and complete_delivery(
        {'summary': summary, 'scopes': scopes, 'export': exported,
         'workbooks': books, 'structural_blockers': blocking})
    problems = blocking + list(exported.get('blockers') or [])
    if not official:
        problems.insert(0, {'code': 'TEMPLATE_SHA256_MISMATCH', 'next_action': '请恢复官方报表模板.xls'})
    validations = []
    for book in books:
        validation, issues = _validate_book(template, book)
        validations.append(validation)
        problems.extend(issues)
    passed = bool(official and complete and not problems and validations)
    if not passed and not problems:
        problems.append({'code': 'INCOMPLETE_DELIVERY', 'next_action': '请核实各预期口径是否齐全且配平。'})
    issues = {issue['issue_id']: issue for issue in map(_issue, problems)}
    gate = {'passed': passed, 'template_sha256_ok': official, 'all_balanced': summary.get('all_balanced') is True,
            'blocking_diagnostics': len(blocking), 'expected_scopes': sorted(scopes),
            'exported_scopes': [book['scope'] for book in books], 'export_status': exported.get('status'),
            'workbook_validations': validations, **_formula_counts(validations)}
    return gate, list(issues.values())


def _publish(job, revision, output, books, validations):
    pending, published, deliveries = [], [], []
    try:
        for book, validation in zip(books, validations):
            source = Path(book['path'])
            name = f'{source.stem}_{job.name[:12]}_r{revision:04d}.xls'
            target = job / 'published' / name
            external = output / name if output else target
            for destination in dict.fromkeys((target, external)):
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    raise AgentError('OUTPUT_EXISTS', '目标文件已存在，请选择其他输出目录。')
                with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    pending.append((temporary, destination))
                    with source.open('rb') as original:
                        shutil.copyfileobj(original, stream)
                if _sha256(temporary) != validation['sha256']:
                    raise AgentError('PUBLISH_INTEGRITY_FAILED', '工作簿在发布前发生变化')
            deliveries.append({**validation, 'path': str(external), 'published_path': str(target)})
        for temporary, destination in pending:
            os.replace(temporary, destination)
            published.append(destination)
    except Exception:
        for destination in published:
            destination.unlink(missing_ok=True)
        raise
    finally:
        for temporary, _ in pending:
            temporary.unlink(missing_ok=True)
    return deliveries


def _evaluate(job, manifest, root, output, ledger=None):
    from scripts.self_evolve import evaluate_report
    from src.xls_adapter import export_reports
    phase1 = _snapshot(job, manifest)
    revision = _revision(job, manifest)
    phase2, phase3 = revision / 'phase2', revision / 'phase3'
    rules = root / 'rules'
    evaluated = evaluate_report(phase1 / 'financial_report.json', rules, output=phase2, source_review=ledger)
    exported = export_reports(phase2, phase3, template=root / '报表模板.xls', mapping_path=rules / 'cas_mapping.json',
                              rules_dir=rules, task_name=Path(manifest['source_pdf']).stem)
    gate, issues = _gate(root, evaluated, exported)
    _write(revision / 'issues.json', issues)
    _write(revision / 'gate.json', gate)
    deliveries = _publish(job, manifest['revision'], output, exported['workbooks'], gate['workbook_validations']) if gate['passed'] else []
    status = 'verified' if gate['passed'] else 'review'
    manifest.update(status=status, current_phase2=str(phase2), current_phase3=str(phase3),
                    current_ledger=str(ledger) if ledger else None, updated_at=_now(), deliverables=deliveries)
    try:
        _write(job / 'manifest.json', manifest)
    except Exception:
        for delivery in deliveries:
            for name in ('published_path', 'path'):
                Path(delivery[name]).unlink(missing_ok=True)
        raise
    summary = evaluated['summary']
    return {'job_id': job.name, 'revision': manifest['revision'], 'source_pdf': manifest['source_pdf'],
            'status': status, 'deliverables': deliveries, 'gate': gate, **_formula_counts(gate['workbook_validations']),
            'summary': {key: summary.get(key) for key in ('all_balanced', 'equation_count', 'diagnostic_count', 'scopes')},
            'issues': [_public_issue(issue) for issue in issues[:5]]}


def _run_one(pdf, root, output, offline):
    job = root / 'output' / 'agent' / 'jobs' / uuid.uuid4().hex
    manifest = {'schema': 'financial_ocr.agent.job.v1', 'job_id': job.name, 'source_pdf': str(pdf),
                'revision': 1, 'generation': 1, 'phase1_generations': [], 'created_at': _now(),
                'overlay_retries': 0, 'page_retries': 0, 'current_ledger': None}
    try:
        from src.pymupdf_lock import open_document
        if not pdf.is_file() or pdf.suffix.lower() != '.pdf':
            raise AgentError('PDF_INVALID', '请提供存在的 PDF 文件')
        job.mkdir(parents=True)
        for folder in ('evidence', 'published'):
            (job / folder).mkdir()
        source = job / 'source.pdf'
        shutil.copyfile(pdf, source)
        manifest['source_sha256'] = _sha256(source)
        with open_document(source) as document:
            manifest['total_pages'] = len(document)
        manifest['page_config'], manifest['canonical_config'] = _engine_config(None, manifest['total_pages'])
        _recognize(job, manifest, root, offline)
        return _evaluate(job, manifest, root, output)
    except Exception as exc:
        error = _error(exc, root)
        logging.error('任务 %s 未通过，%s', job.name, error['message'])
        issue = _issue({**error, 'next_action': '请核实 PDF、离线缓存和页码配置'})
        if job.is_dir():
            manifest.update(status='review', error=error)
            _write(_revision(job, manifest) / 'issues.json', [issue])
            _write(job / 'manifest.json', manifest)
        return {'job_id': job.name if job.is_dir() else None, 'revision': 1, 'source_pdf': str(pdf),
                'status': 'review', 'error': error, 'issues': [_public_issue(issue)], 'deliverables': []}


def _run(args, root):
    output = _absolute(args.output) if args.output else None
    paths = []
    for original_path in args.pdf:
        try:
            paths.append(_absolute(original_path))
        except (OSError, RuntimeError, ValueError):
            paths.append(None)
    jobs = []
    for original_path, pdf in zip(args.pdf, paths):
        if pdf is None:
            error = {'code': 'PDF_INVALID', 'message': '无法解析 PDF 路径，请检查文件路径。'}
            issue = _issue({**error, 'next_action': '请检查 PDF 文件路径后重试'})
            jobs.append({'job_id': None, 'revision': 1, 'source_pdf': str(original_path),
                         'status': 'review', 'error': error, 'issues': [_public_issue(issue)],
                         'deliverables': []})
            continue
        jobs.append(_run_one(pdf, root, output, args.offline))
    status = 'verified' if all(job['status'] == 'verified' for job in jobs) else 'review'
    return {'status': status, 'jobs': jobs, 'job_count': len(jobs), 'formula_total': 26}


def _detail(job, manifest, root):
    from webapp.config import Settings
    from webapp.views import detail_view
    result = {'phase1': str(_generation(job, manifest)), 'phase2': str(_revision(job, manifest) / 'phase2'),
              'ledger': manifest.get('current_ledger')}
    view = detail_view({'id': job.name, 'state': 'review', 'revision': manifest['revision'], 'result': result},
                       Settings(root=root, data=root / 'output' / 'agent', offline=True))
    for table in view['tables']:
        for row in table['rows']:
            row['cells'] = {key: cell for key, cell in row['cells'].items()
                            if cell['period_role'] == 'current' and not cell.get('validation_dependency')}
    return view


def _rows(view, issues, fragments, defaulted, limit):
    from src.subject_corrections import row_id
    candidates = {}
    for table in view['tables']:
        for row in table['rows']:
            for cell in row['cells'].values():
                candidates[cell['id']] = (table, row, cell)
    selected = {}
    for issue in issues:
        for identity in issue['suspect_cells']:
            if identity in candidates:
                selected.setdefault(identity, issue)
    if not selected:
        for identity, (table, row, cell) in candidates.items():
            for issue in issues or [{}]:
                if ((not issue.get('scope') or table['scope'] == issue['scope'])
                        and (not issue.get('kind') or table['kind'] == issue['kind'])
                        and (not issue.get('pages') or cell.get('page') in issue['pages'])):
                    selected[identity] = issue
                    break
    rows = []
    for identity, issue in list(selected.items())[:limit]:
        table, row, cell = candidates[identity]
        fragment, index, column = json.loads(identity)
        source = next(item for item in fragments[fragment]['rows'][index]['cells']
                      if item['column_identifier'] == column)
        source_value = str(source['value']) if source.get('value') is not None else None
        subject_id = row_id(fragment, index)
        subject_editable = bool(row.get('subject_editable') and subject_id in row.get('subject_ids', []))
        actions = ['edit_amount', 'reset_amount'] if cell['editable'] else []
        if subject_editable:
            actions.extend(['edit_subject', 'reset_subject'])
        rows.append({'cell_id': identity, 'row_id': subject_id, 'scope': table['scope'], 'kind': table['kind'],
                     'subject': row['subject'], 'column_label': cell['column_label'], 'period_role': cell['period_role'],
                     'original_pdf_page_no': cell['page'], 'raw_text': source['raw_text'], 'source_value': source_value,
                     'effective_value_yuan': cell['value_yuan'], 'source_unit': cell['unit'], 'unit_multiplier': cell['multiplier'],
                     'amount_editable': cell['editable'], 'subject_editable': subject_editable, 'allowed_actions': actions,
                     'unit_defaulted': fragment in defaulted, 'issue_id': issue.get('issue_id'),
                     **{key: issue.get(key) for key in ('expected_yuan', 'actual_yuan', 'difference_yuan')}})
    return rows


def _inspect(args, root):
    if not 1 <= args.limit <= 100:
        raise AgentError('INVALID_LIMIT', 'limit 必须在 1 至 100 之间')
    job = _job(root, args.job)
    manifest = _manifest(job)
    issues = _read(_revision(job, manifest) / 'issues.json')
    if args.issue:
        issues = [issue for issue in issues if issue['issue_id'] == args.issue]
        if not issues:
            raise AgentError('ISSUE_NOT_FOUND', '当前修订不存在此问题')
    rows, defaulted = [], set()
    if manifest.get('phase1_sha256'):
        report = _read(_snapshot(job, manifest) / 'financial_report.json')
        defaulted = {fragment['statement_id'] for fragment in report['statements']
                     if any('默认按元' in text for text in fragment.get('extraction_warnings', []))}
        fragments = {fragment['statement_id']: fragment for fragment in report['statements']}
        rows = _rows(_detail(job, manifest, root), issues, fragments, defaulted, args.limit)
    return {'status': 'ok', 'job_id': job.name, 'revision': manifest['revision'], 'job_status': manifest['status'],
            'diagnostics': [_public_issue(issue) for issue in issues[:args.limit]], 'rows': rows,
            'unit_defaulted': bool(defaulted), 'page_count': manifest.get('total_pages')}


def _render(args, root):
    from src.pdf_processor import _parse_pages
    from src.pymupdf_lock import open_document
    if not 72 <= args.dpi <= 300:
        raise AgentError('INVALID_DPI', 'DPI 必须在 72 至 300 之间')
    job = _job(root, args.job)
    manifest = _manifest(job)
    pages = _parse_pages(args.pages, manifest['total_pages'])
    if not 1 <= len(pages) <= 12:
        raise AgentError('INVALID_PAGES', '单次须渲染 1 至 12 页')
    rendered = []
    with open_document(job / 'source.pdf') as document:
        for page in pages:
            path = job / 'evidence' / f'page_{page:05d}_{args.dpi}dpi.png'
            pixmap = document[page - 1].get_pixmap(dpi=args.dpi, alpha=False)
            temporary = path.with_name(uuid.uuid4().hex + '.png')
            pixmap.save(str(temporary))
            os.replace(temporary, path)
            rendered.append({'page': page, 'path': str(path), 'sha256': _sha256(path), 'dpi': args.dpi})
    return {'status': 'ok', 'job_id': job.name, 'revision': manifest['revision'], 'pages': rendered}


def _decisions(ledger):
    return ({item['cell_id']: Decimal(item['value_source_unit']) if item['value_source_unit'] else None
             for item in ledger['facts']},
            {item['row_id']: item['value'] for item in ledger['subject_overrides']},
            {item['field']: (item['value'], item.get('original_pdf_page_no')) for item in ledger['metadata_overrides']})


def _overlay(job, manifest, root, value, directory):
    from src.user_overlay import read_overlay
    from webapp.review import ReviewRequest, build_review, validate_request
    if not isinstance(value, dict) or value.pop('schema', None) != 'agent_review_request_v1':
        raise AgentError('INVALID_OVERLAY', 'overlay 必须使用 agent_review_request_v1')
    evidence = value.pop('evidence', [])
    if not isinstance(evidence, list) or any(not isinstance(item, (str, dict)) for item in evidence):
        raise AgentError('INVALID_EVIDENCE', 'evidence 必须为证据引用数组')
    for reference in evidence:
        if isinstance(reference, dict):
            for key in ('page', 'original_pdf_page_no'):
                if key in reference and (type(reference[key]) is not int or not 1 <= reference[key] <= manifest['total_pages']):
                    raise AgentError('INVALID_EVIDENCE', '证据页码超出原始 PDF')
    value.setdefault('base_revision', manifest['revision'])
    request = ReviewRequest.model_validate(value)
    if request.base_revision != manifest['revision']:
        raise AgentError('REVISION_CONFLICT', 'overlay base_revision 与任务不一致')
    view = _detail(job, manifest, root)
    validated = validate_request(request, view)
    previous = manifest.get('current_ledger')
    ledger_path = build_review(_generation(job, manifest) / 'financial_report.json', previous, validated,
                               directory / 'review', root / 'rules', review_origin='agent_visual_review',
                               evidence=evidence)
    ledger = _read(ledger_path)
    old, new = _decisions(read_overlay(previous)), _decisions(ledger)
    if old == new:
        raise AgentError('NO_CHANGES', '审核记录没有变化')
    cells = {cell['id']: cell for table in view['tables'] for row in table['rows'] for cell in row['cells'].values()}
    subjects = {identity: row['subject'] for table in view['tables'] for row in table['rows']
                for identity in row.get('subject_ids', [])}
    def amount_unchanged(edit):
        cell = cells[edit.cell_id]
        current = Decimal(cell['value']) if cell['value'] is not None else None
        if edit.value == '':
            return current is None and (cell.get('missing_reason') in ('blank', 'dash')
                                        or not (cell.get('raw_text') or '').strip())
        return current is not None and new[0][edit.cell_id] == current

    unchanged = (not any(set(before) - set(after) for before, after in zip(old, new))
                 and all(amount_unchanged(edit) for edit in request.edits)
                 and all(subjects[edit.row_id] == edit.value for edit in request.subject_overrides)
                 and all(view['basic_info'].get(edit.field) == edit.value and not edit.original_pdf_page_no
                         for edit in request.metadata))
    if unchanged:
        raise AgentError('NO_CHANGES', '提交内容与当前值相同')
    return ledger_path


def _retry(args, root):
    job = _job(root, args.job)
    output = _absolute(args.output) if args.output else None
    with FileLock(job / '.lock'):
        manifest = _manifest(job)
        if args.base_revision != manifest['revision']:
            raise AgentError('REVISION_CONFLICT', f"当前修订为 {manifest['revision']}")
        if manifest.get('phase1_sha256') or manifest.get('phase1_generations') or args.overlay:
            _snapshot(job, manifest)
        value = _read(_absolute(args.overlay or args.page_config))
        directory = job / 'revisions' / f"{manifest['revision'] + 1:04d}"
        generation = None
        ledger = None
        directory.mkdir(parents=True)
        try:
            if args.overlay:
                if manifest['overlay_retries'] >= MAX_OVERLAY_RETRIES:
                    raise AgentError('OVERLAY_LIMIT', '已达到 3 轮审核重试上限')
                ledger = _overlay(job, manifest, root, value, directory)
                manifest['overlay_retries'] += 1
                _write(job / 'manifest.json', manifest)
            else:
                if manifest['page_retries'] >= MAX_PAGE_RETRIES:
                    raise AgentError('PAGE_CONFIG_LIMIT', '已达到 2 轮页码重识别上限')
                if not isinstance(value, dict):
                    raise AgentError('INVALID_PAGE_CONFIG', '页码配置必须是 JSON 对象')
                engine, canonical = _engine_config(value, manifest['total_pages'])
                if canonical == manifest['canonical_config']:
                    raise AgentError('NO_CHANGES', '页码配置没有变化')
                manifest['page_retries'] += 1
                next_manifest = dict(manifest, page_config=engine, canonical_config=canonical,
                                     current_ledger=None, generation=manifest['generation'] + 1)
                generation = _generation(job, next_manifest)
                if generation.exists():
                    generation = None
                    raise AgentError('GENERATION_EXISTS', '目标阶段一目录已存在')
                _write(job / 'manifest.json', manifest)
                manifest = next_manifest
                _recognize(job, manifest, root, args.offline)
            manifest['revision'] += 1
            manifest.pop('error', None)
            return _evaluate(job, manifest, root, output, ledger)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            if generation:
                shutil.rmtree(generation, ignore_errors=True)
            raise


def build_parser():
    parser = AgentParser(allow_abbrev=False)
    parser.add_argument('--app-root', type=_absolute)
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', allow_abbrev=False)
    check.add_argument('--setup', action='store_true')
    check.add_argument('--no-install', action='store_true')
    run = commands.add_parser('run', allow_abbrev=False)
    run.add_argument('--pdf', action='append', required=True)
    inspect = commands.add_parser('inspect', allow_abbrev=False)
    inspect.add_argument('--issue')
    inspect.add_argument('--limit', type=int, default=10)
    render = commands.add_parser('render-pages', allow_abbrev=False)
    render.add_argument('--pages', required=True)
    render.add_argument('--dpi', type=int, default=180)
    retry = commands.add_parser('retry', allow_abbrev=False)
    retry.add_argument('--base-revision', type=int, required=True)
    group = retry.add_mutually_exclusive_group(required=True)
    group.add_argument('--overlay')
    group.add_argument('--page-config')
    for command in (run, retry):
        command.add_argument('--output')
        command.add_argument('--offline', action='store_true')
    for command in (inspect, render, retry):
        command.add_argument('--job', required=True)
    return parser


def main(argv=None):
    root = APP_ROOT
    handlers = {'check': _check, 'run': _run, 'inspect': _inspect, 'render-pages': _render, 'retry': _retry}
    with redirect_stdout(sys.stderr):
        try:
            args = build_parser().parse_args(argv)
            root = args.app_root or root
            response = handlers[args.command](args, root)
        except SystemExit as exc:
            response = ({'status': 'ok', 'commands': list(handlers)} if not exc.code else
                        {'status': 'error', 'error': {'code': 'INVALID_ARGUMENTS', 'message': '请检查命令参数'}})
        except Exception as exc:
            response = {'status': 'error', 'error': _error(exc, root)}
    try:
        output = _json({'schema': SCHEMA, **response})
        output.encode('utf-8')
    except (TypeError, ValueError, RecursionError):
        response = {'status': 'error', 'error': {
            'code': 'INVALID_RESPONSE', 'message': '命令返回了无法编码的数据，已隐藏详细内容。'}}
        output = _json({'schema': SCHEMA, **response})
    print(output, flush=True)
    return {'review': 2, 'error': 1}.get(response['status'], 0)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    logging.basicConfig(level=logging.INFO, format='%(message)s', stream=sys.stderr)
    raise SystemExit(main())
