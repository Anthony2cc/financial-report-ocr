"""Presentation-only projection of FinancialReport, effective values and diagnostics."""
from decimal import Decimal
from collections import OrderedDict, defaultdict
import ast
import hashlib
import json
from pathlib import Path
import threading
import fitz
from src.pymupdf_lock import open_document
from src.schema import FinancialReport
from src.xls_adapter import _cell_id
from src.artifact_paths import path_payload, resolve_artifact
from src.periods import parse_period, select_period_blocks
from src.phase3_input import AdapterError
from src.reconciler import VALIDATION_PERIOD, VALIDATION_POLICY_VERSION

KINDS={'balance_sheet':'资产负债表','income_statement':'利润表','cash_flow':'现金流量表',
       'equity_changes':'所有者权益变动表','cash_flow_supplement':'现金流量表补充资料'}
SCOPES={'consolidated':'合并','parent':'母公司','standalone':'单体','unknown':'口径待确认'}
SUBTYPES={'main':'主表','indirect_reconciliation':'间接法调节','non_cash':'非现金事项','cash_change':'现金变动'}
SUPPLEMENT_SECTIONS=('indirect_reconciliation','non_cash','cash_change')


_REPORT_SCOPE_LABELS = {
    'consolidated': '合并报表',
    'parent': '母公司报表',
    'standalone': '单体报表',
}


def _report_scopes(report, result):
    """Collect report-level scopes, including scopes not exported in this run."""
    scopes = set()
    info = report.basic_info
    for value in list(getattr(info, 'included_scopes', []) or []) + list(getattr(report, 'expected_scopes', []) or []):
        value = getattr(value, 'value', value)
        if value and value != 'unknown':
            scopes.add(value)
    for statement in getattr(report, 'statements', []) or []:
        value = getattr(getattr(statement, 'scope', None), 'value', getattr(statement, 'scope', None))
        if value and value != 'unknown':
            scopes.add(value)
    for value in result.get('scopes', []) or []:
        value = getattr(value, 'value', value)
        if value and value != 'unknown':
            scopes.add(value)
    for workbook in result.get('workbooks', []) or []:
        value = workbook.get('scope')
        if value and value != 'unknown':
            scopes.add(value)
    return scopes


def _project_workbook_metadata(view, report, result):
    """Project only workbook-level metadata from the basic-info sheet.

    A dual-scope report keeps its task-level scope description even when only
    one workbook was exported successfully; a single-scope report may use the
    exported workbook's label.
    """
    scopes = _report_scopes(report, result)
    multi_scope = (len(scopes) > 1
                   or getattr(report.basic_info, 'scope_mode', '') == 'consolidated_and_parent')
    if getattr(report.basic_info, 'scope_mode', '') == 'consolidated_and_parent':
        scopes.update(('consolidated', 'parent'))
    if multi_scope:
        if 'report_scope' not in view['basic_info']:
            order = ('consolidated', 'parent', 'standalone')
            labels = [_REPORT_SCOPE_LABELS[value] for value in order if value in scopes]
            if labels:
                view['basic_info']['report_scope'] = '、'.join(labels)
    for workbook in result.get('workbooks', []) or []:
        plan = read(Path(workbook['path']).parent / 'mapping_plan.json', {})
        for item in plan.get('metadata', []) or []:
            if item.get('status') != 'write' or item.get('sheet') != '报表基本信息':
                continue
            if item.get('field') == 'report_scope' and multi_scope:
                continue
            view['basic_info'][item['field']] = item['value']
        break

def read(path,default=None):
    return path_payload(json.loads(Path(path).read_text(encoding='utf-8')), Path(path).parent, relative=False) if path and Path(path).is_file() else default


def combine_supplement_tables(tables):
    """One presentation per scope and complete flow period; source cells survive."""
    result, groups = [], {}
    for table in tables:
        if table['subtype'] == 'cash_composition':
            continue
        if table['kind'] != 'cash_flow_supplement' or table['subtype'] not in SUPPLEMENT_SECTIONS:
            result.append(table)
            continue
        period = parse_period(table['period'])
        # Unknown dates and endpoint-only headings do not prove one shared flow.
        key = (table['scope'], table['period_role'], period.key) if period and not period.instantaneous else ('unconfirmed', table['id'])
        if key not in groups:
            group = {**table, 'id': 'supplement/' + json.dumps(key, ensure_ascii=False),
                     'subtype': 'supplement', 'subtype_label': '', 'sections': [], 'rows': [], 'columns': []}
            groups[key] = group
            result.append(group)
        groups[key]['sections'].append(table)
    for group in groups.values():
        group['sections'].sort(key=lambda section: SUPPLEMENT_SECTIONS.index(section['subtype']))
        group['rows'] = [row for section in group['sections'] for row in section['rows']]
    return result


DASH_TEXTS={'', '—', '——', '–', '-', '--', '---', '－', '…', '...', '/'}
TOTAL_MARKERS=('合计','总计','小计')


def _cell_blank(cell):
    """A printed blank/dash cell, including user-cleared and assumed-zero cells."""
    if cell.get('value') not in (None, ''):
        return False
    if cell.get('missing_reason') in ('blank', 'dash'):
        return True
    return (cell.get('raw_text') or '').strip() in DASH_TEXTS


def _matrix_header(columns):
    """Build HTML-style multi-level header cells from original header paths."""
    paths=[]
    for column in columns:
        path=[part for part in (column.get('header_path') or []) if part]
        paths.append(path or [column.get('label') or ''])
    depth=max((len(path) for path in paths), default=1)
    rows=[]
    for level in range(depth):
        row, index=[], 0
        while index < len(paths):
            path=paths[index]
            if level >= len(path):
                index += 1
                continue
            prefix=path[:level+1]
            end=index+1
            while end < len(paths) and len(paths[end]) > level and paths[end][:level+1] == prefix:
                end += 1
            item={'label':path[level], 'span':end-index}
            # A path that ends here occupies the remaining header rows.
            if level < depth-1 and all(len(paths[k]) <= level+1 for k in range(index, end)):
                item['rowspan']=depth-level
            row.append(item)
            index=end
        rows.append(row)
    return rows


def _cell_view(ref, effective, kind, block, row_type):
    cell=ref.cell
    cid=_cell_id(ref)
    item=effective.get(cid) or {}
    metadata=item.get('metadata') or {}
    value=item['effective_value_yuan'] if item else (
        str(cell.value*cell.unit_multiplier_to_yuan)
        if cell.value is not None and cell.unit_multiplier_to_yuan else None)
    if cell.value is None and not item.get('repaired'):
        value=None
    shown=(str(Decimal(value)/cell.unit_multiplier_to_yuan)
           if value is not None and cell.unit_multiplier_to_yuan else None)
    source=cell.source.model_dump(mode='json')
    page=source.get('original_pdf_page_no')
    if shown is None and cell.value is not None:
        shown=str(cell.value)
    required=bool(metadata.get('validation_required', block.period_role=='current'))
    return {'id':cid, 'value':shown, 'value_yuan':value, 'raw_text':cell.raw_text,
            'unit':cell.unit.value,
            'multiplier':str(cell.unit_multiplier_to_yuan) if cell.unit_multiplier_to_yuan else None,
            'source_value':str(cell.value) if cell.value is not None else None,
            'missing_reason':cell.missing_reason, 'page':page, 'source':source,
            'validation_required':required, 'kind':kind,
            'period_role':block.period_role, 'column_label':cell.column_label,
            'editable':row_type!='section' and required}


def _period_columns(blocks):
    columns, key_maps, used=[], {}, set()
    for block in blocks:
        local={}
        for column in block.columns:
            base=column.semantic_identifier or column.identifier
            key, suffix=base, 2
            while key in used:
                key=f'{base}#{suffix}'
                suffix += 1
            used.add(key)
            local[base]=key
            columns.append({'id':key,
                            'label':column.label or ('金额列 ' + str(column.matrix_column_index+1)),
                            'header_path':list(column.header_path), 'role':column.role,
                            'period_role':block.period_role, 'period':block.period})
        key_maps[block.identifier]=local
    return columns, key_maps


def _merge_rows(blocks, key_maps, effective, kind, editable_override=None):
    """One physical-looking row per subject, with every period side by side."""
    rows, index = [], {}
    for block in blocks:
        local_counts={}
        for row in block.rows:
            base=row.subject_normalized if row.row_type=='section' else row.subject_raw
            occurrence=local_counts.get(base, 0)
            local_counts[base]=occurrence+1
            key=(base, occurrence)
            if key not in index:
                index[key]=len(rows)
                rows.append({'id':row.row_id, 'subject':row.subject_raw, 'type':row.row_type,
                             'note':row.note_reference, 'cells':{}, 'subject_ids':[],
                             'subject_editable':False})
            target=rows[index[key]]
            from src.subject_corrections import row_id as source_row_id
            for ref in row.cells.values():
                identity=source_row_id(ref.fragment_id, ref.fragment_row_index)
                if identity not in target['subject_ids']:
                    target['subject_ids'].append(identity)
            if row.row_type == 'account' and block.period_role != 'prior' and editable_override is not False:
                target['subject_editable']=True
            if not target.get('note') and row.note_reference:
                target['note']=row.note_reference
            for semantic, ref in row.cells.items():
                column_id=key_maps[block.identifier].get(semantic)
                if column_id is None:
                    continue
                item=_cell_view(ref, effective, kind, block, row.row_type)
                item['column_id']=column_id
                if editable_override is not None:
                    item['editable']=bool(editable_override and item['editable'])
                target['cells'][column_id]=item
    return rows


def _ordered_blocks(blocks):
    return sorted(blocks, key=lambda block: ({'current':0, 'prior':1}.get(block.period_role, 2),
                                             block.period or ''))


def _scope_period_selection(logicals):
    """Choose one consistent current block set for every reporting scope."""
    grouped = defaultdict(lambda: defaultdict(list))
    for logical in logicals:
        scope = logical.scope.value
        main_blocks = [block for block in logical.period_blocks
                       if block.period_role == 'current']
        if main_blocks:
            grouped[scope][(logical.kind.value, 'main')].extend(main_blocks)
        for subtable in logical.subtables:
            blocks = [block for block in subtable.period_blocks
                      if block.period_role == 'current']
            if blocks:
                grouped[scope][(logical.kind.value, subtable.subtable_type)].extend(blocks)
    selected, errors = {}, {}
    for scope, groups in grouped.items():
        try:
            selected[scope] = select_period_blocks(dict(groups))
        except AdapterError as exc:
            errors[scope] = str(exc)
    return selected, errors


def _statement_table(logical, blocks, fragments, effective, subtype, subtype_label, protected,
                     *, selected_block=None, selection_error=None):
    """Project only the latest confirmed reporting-period block(s)."""
    current_blocks = ([selected_block] if selected_block is not None else
                      _ordered_blocks([block for block in blocks if block.period_role == 'current']))
    if not current_blocks:
        return None
    fragment_ids={fid for block in current_blocks for fid in block.fragment_ids}
    fragment_ids.update(ref.fragment_id for block in current_blocks
                        for row in block.rows for ref in row.cells.values())
    meta=[fragments[fid] for fid in fragment_ids if fid in fragments]
    title=next((fragment.title for fragment in meta if fragment.title), KINDS[logical.kind.value])
    units=list(dict.fromkeys(fragment.unit.value for fragment in meta
                             if fragment.unit.value != 'unknown'))
    pages={page for fragment in meta for page in fragment.original_pdf_pages}
    pages.update(ref.cell.source.original_pdf_page_no for block in current_blocks
                 for row in block.rows for ref in row.cells.values()
                 if ref.cell.source.original_pdf_page_no)
    pages=sorted(pages)
    current=current_blocks[0]
    table={'id':logical.logical_statement_id+'/'+subtype, 'scope':logical.scope.value,
           'kind':logical.kind.value, 'title':title,
           'unit':units[0] if units else 'unknown', 'units':units, 'pages':pages,
           'subtype':subtype, 'subtype_label':subtype_label,
           'period_role':'current', 'period':current.period,
           'validation_included':True,
           'equity':logical.kind.value=='equity_changes',
           'fold_count':0, 'fold_default':False}
    if selection_error:
        table['period_selection_error'] = selection_error
    if table['equity']:
        columns, key_maps=_period_columns(current_blocks)
        rows=_merge_rows(current_blocks, key_maps, effective, logical.kind.value)
        table.update(columns=columns, header_rows=_matrix_header(columns), rows=rows)
        return table
    columns, key_maps=_period_columns(current_blocks)
    rows=_merge_rows(current_blocks, key_maps, effective, logical.kind.value)
    table.update(columns=columns, header_rows=_matrix_header(columns), rows=rows)
    protected=set(protected)
    protected_subjects=set()
    for block in blocks:
        for source_row in block.rows:
            if any(_cell_id(ref) in protected for ref in source_row.cells.values()):
                protected_subjects.add((source_row.row_type, source_row.subject_raw))
                protected_subjects.add((source_row.row_type, source_row.subject_normalized))
    folding=[]
    for row in rows:
        if row['type'] != 'account' or any(marker in (row.get('subject') or '') for marker in TOTAL_MARKERS):
            continue
        cells=list(row['cells'].values())
        if ((row['type'], row.get('subject')) in protected_subjects
                or any(cell['id'] in protected for cell in cells)):
            continue
        if all(_cell_blank(cell) for cell in cells):
            folding.append(row)
    table['fold_count']=len(folding)
    table['fold_default']=len(folding) > 10
    if table['fold_default']:
        for row in folding:
            row['folded']=True
    return table


def _validation_dependency_tables(logical, blocks, fragments, effective, subtype, subtype_label):
    """Project required comparative source cells without adding report columns."""
    result=[]
    for block in _ordered_blocks([block for block in blocks if block.period_role=='prior']):
        required_ids={_cell_id(ref) for row in block.rows for ref in row.cells.values()
                      if (effective.get(_cell_id(ref)) or {}).get('metadata',{}).get('validation_required')}
        if not required_ids:
            continue
        fragment_ids={fid for fid in block.fragment_ids}
        fragment_ids.update(ref.fragment_id for row in block.rows for ref in row.cells.values())
        meta=[fragments[fid] for fid in fragment_ids if fid in fragments]
        title=next((fragment.title for fragment in meta if fragment.title), KINDS[logical.kind.value])
        units=list(dict.fromkeys(fragment.unit.value for fragment in meta
                                 if fragment.unit.value != 'unknown'))
        columns,key_maps=_period_columns([block])
        rows=_merge_rows([block], key_maps, effective, logical.kind.value)
        for row in rows:
            row['cells']={key:cell for key,cell in row['cells'].items() if cell['id'] in required_ids}
        rows=[row for row in rows if row['cells']]
        if not rows:
            continue
        used_columns={column_id for row in rows for column_id in row['cells']}
        result.append({'id':logical.logical_statement_id+'/'+subtype+'/dependency/'+block.identifier,
                       'scope':logical.scope.value, 'kind':logical.kind.value, 'title':title,
                       'unit':units[0] if units else 'unknown', 'units':units,
                       'subtype':subtype, 'subtype_label':subtype_label,
                       'period_role':'prior', 'period':block.period,
                       'columns':[column for column in columns if column['id'] in used_columns],
                       'rows':rows})
    return result


def _index_validation_dependencies(table, dependencies):
    """Keep required cells in the existing review allowlist, outside columns."""
    rows=table.get('rows') or []
    if not rows:
        return
    anchor=next((row for row in rows if row.get('type')=='account'), rows[0])
    for dependency in dependencies:
        for row in dependency['rows']:
            for cell in row['cells'].values():
                anchor['cells']['__validation_dependency__'+cell['id']]={**cell, 'validation_dependency':True}


def detail_content_version(job, settings):
    """Cheap identity for the published content, separate from live job status."""
    result = job['result'] or {}
    phase1 = result.get('phase1') or job.get('phase1_path')
    phase2 = result.get('phase2')
    source_pdf = settings.data / 'jobs' / job['id'] / 'source.pdf'
    paths = [source_pdf]
    if phase1:
        paths.extend(Path(phase1) / name for name in ('financial_report.json', 'run_summary.json'))
    if phase2:
        paths.extend(Path(phase2) / name for name in ('financial_report.json', 'effective_values.json', 'run.json'))
    if result.get('ledger'):
        paths.append(Path(result['ledger']))
    paths.extend(Path(w['path']).parent / 'mapping_plan.json' for w in result.get('workbooks', []))
    identity = [job['id'], job['revision'], job.get('state'), result.get('export_warnings', []),
                result.get('structural_blockers', []), result.get('summary', {}),
                result.get('missing_tables', {}), result.get('needs_page_input', False),
                result.get('needs_scope_confirmation', False),
                job.get('state') == 'ocr' and not result.get('phase1'), job.get('pdf_sha256')]
    for path in paths:
        try:
            stat = path.stat()
            item = [str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
            identity.append(item)
        except FileNotFoundError:
            identity.append([str(path), None])
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


class DetailViewCache:
    """Bounded presentation cache only; reviews and export still revalidate files."""
    def __init__(self, max_entries=8):
        self.max_entries = max_entries
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def clear(self):
        with self.lock:
            self.entries.clear()

    def get(self, job, settings, version):
        key = (job['id'], version)
        with self.lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                return self.entries[key]
        view = detail_view(job, settings)
        view.pop('job', None)
        # Do not cache a projection if the worker published files while reading.
        if detail_content_version(job, settings) == version:
            with self.lock:
                self.entries[key] = view
                self.entries.move_to_end(key)
                while len(self.entries) > self.max_entries:
                    self.entries.popitem(last=False)
        return view

def detail_view(job,settings):
    result=job['result'] or {}
    phase1=Path(result.get('phase1') or job['phase1_path']) if result.get('phase1') or job.get('phase1_path') else None
    phase2=Path(result['phase2']) if result.get('phase2') else None
    report_path=(phase2/'financial_report.json' if phase2 and (phase2/'financial_report.json').is_file()
                 else phase1/'financial_report.json' if phase1 else None)
    pdf=settings.data/'jobs'/job['id']/'source.pdf'
    if not pdf.is_file() and (job.get('error') or {}).get('code') in ('CLEANUP_PENDING', 'CLEANUP_FAILED'):
        page_count=0
    else:
        with open_document(pdf) as document: page_count=len(document)
    view={'job':job,'page_count':page_count,'tables':[],'retained_tables':[],'diagnostics':[], 'repair_logs':[],
          'basic_info':{},'page_map':{},'export_warnings':list(result.get('export_warnings',[])),
          'manual_cells':[], 'manual_metadata':[], 'manual_subjects':[], 'subject_repair_logs':[],
          'validation_dependencies':[],
          'export_scopes':(result.get('export') or {}).get('scopes', {}),
          'summary':{},'structural_blockers':list(result.get('structural_blockers',[])),
          'missing_tables':result.get('missing_tables',{}),'needs_page_input':result.get('needs_page_input',False),
          'needs_scope_confirmation':result.get('needs_scope_confirmation',False)}
    # Stage one writes the report before its completion summary. Do not publish
    # or cache partial JSON while the worker is still writing the initial run.
    if (not report_path or not report_path.is_file() or not (phase1/'run_summary.json').is_file()
            or (job.get('state') == 'ocr' and not result.get('phase1'))): return view
    report=FinancialReport.model_validate_json(report_path.read_text())
    effective={v['cell_id']:v for v in read(phase2/'effective_values.json',[]) } if phase2 else {}
    run=read(phase2/'run.json',{}) if phase2 else {}
    view.update(diagnostics=run.get('diagnostics',[]),repair_logs=run.get('repair_logs',[]),
                basic_info=report.basic_info.model_dump(mode='json'),page_map=report.page_map,
                summary=run.get('summary',{}))
    view['requires_revalidation'] = bool(run) and (
        view['summary'].get('validation_period') != VALIDATION_PERIOD
        or view['summary'].get('validation_policy_version') != VALIDATION_POLICY_VERSION)
    selection=read(phase1/'run_summary.json',{})
    markdown_path=selection.get('initial_markdown_path') or selection.get('markdown_path')
    view['initial_markdown_available']=bool(markdown_path and Path(markdown_path).is_file())
    view['structural_blockers'].extend(selection.get('structural_blockers',[]))
    view['recognition_warnings']=selection.get('recognition_warnings',[])
    if phase2 and (phase2/'financial_report.json').is_file():
        view['structural_blockers'] = list(result.get('structural_blockers', [])) + [
            dict(d, severity='warning' if d.get('status') == 'warning' else 'blocking')
            for d in run.get('diagnostics', []) if d.get('rule_id', '').startswith('input.')]
        view['needs_scope_confirmation'] = any(f.scope.value == 'unknown' for f in report.statements)
    view['retained_tables']=[{'title':table.title, 'reason':table.reason,
                             'source':table.source.model_dump(mode='json'), 'rows':table.raw_cells}
                            for table in report.excluded_tables if table.raw_table_html]
    view['export_warnings'].extend(selection.get('supplement_warnings',[]))
    view['missing_tables']=selection.get('missing_tables',view['missing_tables'])
    view['needs_page_input']=view['needs_page_input'] or any(
        kind in ('balance_sheet','income_statement','cash_flow','equity_changes')
        for kinds in view['missing_tables'].values() for kind in kinds)
    facts=run.get('source_review',{}).get('facts',[])
    view['manual_cells']=[v['cell_id'] for v in facts if v.get('review_origin')=='user_web_review']
    for item in run.get('source_review',{}).get('metadata_overrides',[]):
        view['basic_info'][item['field']]=item['value']
        view['basic_info'][item['field']+'_evidence']={'raw_text':item['value'],'source':{'original_pdf_page_no':item['original_pdf_page_no']}}
        view['manual_metadata'].append(item['field'])
    # Use workbook metadata only from the actual report-basic-info sheet.
    _project_workbook_metadata(view, report, result)
    from src.export_diagnostics import current_sources, export_issue, deduplicate_issues
    from src.subject_corrections import row_id as source_row_id
    view['manual_subjects']=[item['row_id'] for item in run.get('source_review', {}).get('subject_overrides', [])]
    view['subject_repair_logs']=[]
    for fragment in report.statements:
        for index, row in enumerate(fragment.rows):
            if row.subject_correction:
                ids=[json.dumps([fragment.statement_id, index, cell.column_identifier], ensure_ascii=False, separators=(',', ':'))
                     for cell in row.cells]
                sources=current_sources(report, effective, ids=ids)
                view['subject_repair_logs'].append({**row.subject_correction,
                    'row_id':source_row_id(fragment.statement_id, index),
                    'scope':fragment.scope.value, 'kind':fragment.kind.value,
                    'pages':sorted({cell.source.original_pdf_page_no for cell in row.cells if cell.source.original_pdf_page_no}),
                    'suspect_cells':[source['cell_id'] for source in sources]})
    # Old cached blockers may predate source-locatable messages. Project only
    # explicitly identified source rows/pages, never invent coordinates.
    for collection in ('structural_blockers', 'export_warnings'):
        enriched=[]
        for item in view[collection]:
            severity=item.get('severity', 'warning' if item.get('status') == 'warning' else 'blocking')
            if severity != 'blocking':
                enriched.append(item)
                continue
            metadata=item.get('metadata') or {}
            scope=item.get('scope') or metadata.get('scope')
            kind=item.get('kind') or metadata.get('kind')
            subjects=item.get('subjects') or [item.get('subject') or metadata.get('subject')]
            message=item.get('message') or item.get('description') or '报表结构或适配尚未确认，请对照原 PDF 核实'
            # Older mapping exceptions recorded only "kind: ['subject']".
            # Recover that explicit evidence instead of highlighting every table.
            prefix, separator, remainder=message.partition(':')
            if separator and prefix in KINDS:
                kind=kind or prefix
                try:
                    names=ast.literal_eval(remainder.strip()) if len(remainder) < 4000 else None
                    if isinstance(names, list) and all(isinstance(name, str) for name in names):
                        subjects=names
                except (ValueError, SyntaxError):
                    pass
                message='科目或报表适配存在歧义，请对照原 PDF 核实科目名称、金额及期间'
            ids=item.get('suspect_cells') or ([item['source']['cell_id']]
                if isinstance(item.get('source'), dict) and item['source'].get('cell_id') else None)
            sources=current_sources(report, effective, scope=scope, kind=kind, ids=ids,
                                    fragment_ids=item.get('fragment_ids') or metadata.get('fragment_ids'),
                                    pages=item.get('original_pdf_pages') or metadata.get('original_pdf_pages'))
            if not ids and any(subjects):
                sources=[source for source in sources if source['subject'] in subjects]
            if item.get('sources') and item.get('suspect_cells'):
                enriched.append(item)
            else:
                if not any('一' <= char <= '鿿' for char in message):
                    message='科目或报表适配存在歧义，请对照原 PDF 核实科目名称、金额及期间'
                enriched.append({**item, **export_issue(item.get('code') or item.get('rule_id') or 'STRUCTURE_BLOCKED',
                    message, scope=scope, kind=kind, sources=sources)})
        view[collection]=deduplicate_issues(enriched)
    structural_rules={item.get('rule_id') for item in view['structural_blockers'] if item.get('rule_id')}
    view['diagnostics']=[item for item in view['diagnostics'] if item.get('rule_id') not in structural_rules]
    protected=set(view['manual_cells'])
    protected.update(item.get('cell_id') for item in view['repair_logs'] if item.get('cell_id'))
    for item in view['diagnostics'] + view['structural_blockers'] + view['export_warnings'] + view['subject_repair_logs']:
        protected.update(item.get('suspect_cells') or [])
    manual_rows=set(view['manual_subjects'])
    protected.update(source['cell_id'] for source in current_sources(report, effective)
                     if source_row_id(*json.loads(source['cell_id'])[:2]) in manual_rows)
    excluded_cells=set()
    for logical in report.logical_statements:
        for sub in logical.subtables:
            if sub.subtable_type=='cash_composition':
                excluded_cells.update(_cell_id(ref) for block in sub.period_blocks
                                      for row in block.rows for ref in row.cells.values())
                view['requires_revalidation']=True
    fragments={f.statement_id:f for f in report.statements}
    scope_selections, scope_selection_errors = _scope_period_selection(report.logical_statements)
    for logical in report.logical_statements:
        scope = logical.scope.value
        if logical.period_blocks:
            key = (logical.kind.value, 'main')
            dependencies=_validation_dependency_tables(
                logical, logical.period_blocks, fragments, effective, 'main', '主表')
            selected_block = scope_selections.get(scope, {}).get(key)
            selection_error = scope_selection_errors.get(scope)
            table=_statement_table(logical, logical.period_blocks, fragments,
                                   effective, 'main', '主表', protected,
                                   selected_block=selected_block, selection_error=selection_error)
            if table is not None:
                _index_validation_dependencies(table, dependencies)
                view['tables'].append(table)
            view['validation_dependencies'].extend(dependencies)
        for sub in logical.subtables:
            if sub.subtable_type=='cash_composition' or not sub.period_blocks:
                continue
            subtype_label=SUBTYPES.get(sub.subtable_type,sub.subtable_type)
            key = (logical.kind.value, sub.subtable_type)
            dependencies=_validation_dependency_tables(
                logical, sub.period_blocks, fragments, effective, sub.subtable_type, subtype_label)
            selected_block = scope_selections.get(scope, {}).get(key)
            selection_error = scope_selection_errors.get(scope)
            table=_statement_table(logical, sub.period_blocks, fragments, effective,
                                   sub.subtable_type, subtype_label, protected,
                                   selected_block=selected_block, selection_error=selection_error)
            if table is not None:
                _index_validation_dependencies(table, dependencies)
                view['tables'].append(table)
            view['validation_dependencies'].extend(dependencies)
    view['tables']=combine_supplement_tables(view['tables'])
    def excluded(item):
        metadata=item.get('metadata',{})
        return (item.get('subtable_type')=='cash_composition' or item.get('subtable')=='cash_composition'
                or metadata.get('subtable_type')=='cash_composition' or item.get('cell_id') in excluded_cells
                or (bool(item.get('suspect_cells')) and set(item['suspect_cells'])<=excluded_cells))
    view['diagnostics']=[item for item in view['diagnostics'] if not excluded(item)]
    view['repair_logs']=[item for item in view['repair_logs'] if not excluded(item)]
    view['export_warnings']=[item for item in view['export_warnings'] if not excluded(item)]
    view['manual_cells']=[cell for cell in view['manual_cells'] if cell not in excluded_cells]
    view['scopes']=list(dict.fromkeys(t['scope'] for t in view['tables']))
    view['manual_review']=read(result.get('ledger'),{}).get('web_review')
    return view
