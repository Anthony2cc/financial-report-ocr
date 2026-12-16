"""Chinese, source-locatable export diagnostics shared by phase three and the UI."""
from decimal import Decimal
import json

SCOPES = {'consolidated': '合并口径', 'parent': '母公司口径', 'standalone': '单体口径',
          'unknown': '待确认口径'}
KINDS = {'balance_sheet': '资产负债表', 'income_statement': '利润表', 'cash_flow': '现金流量表',
         'equity_changes': '所有者权益变动表', 'cash_flow_supplement': '现金流量表补充资料'}


def cell_id(ref):
    return json.dumps([ref.fragment_id, ref.fragment_row_index, ref.cell.column_identifier],
                      ensure_ascii=False, separators=(',', ':'))


def current_sources(report, effective=None, *, scope=None, kind=None, ids=None,
                    fragment_ids=None, pages=None, include_noncurrent=False):
    """All source cells in each involved physical row.

    By default this remains the export-safe view of current-period cells.  A
    caller diagnosing a missing current period may explicitly request the
    table's non-current candidates with ``include_noncurrent=True``; keeping
    that opt-in here prevents normal export diagnostics from ever pulling
    comparison columns into their suspect list.
    """
    selected = set(ids) if ids is not None else None
    selected_rows = set()
    for identity in selected or ():
        try:
            parts = json.loads(identity)
            if (isinstance(parts, list) and len(parts) == 3 and isinstance(parts[0], str)
                    and type(parts[1]) is int):
                selected_rows.add((parts[0], parts[1]))
        except (ValueError, TypeError):
            continue
    fragments = set(fragment_ids or [])
    page_set = set(pages or [])
    effective = effective or {}
    sources, seen = [], set()
    for logical in report.logical_statements:
        if scope and logical.scope.value != scope or kind and logical.kind.value != kind:
            continue
        blocks = list(logical.period_blocks) + [block for sub in logical.subtables
                  if sub.subtable_type != 'cash_composition' for block in sub.period_blocks]
        for block in blocks:
            if not include_noncurrent and block.period_role != 'current':
                continue
            for row in block.rows:
                refs = list(row.cells.values())
                if selected is not None and not any(cell_id(ref) in selected or
                        (ref.fragment_id, ref.fragment_row_index) in selected_rows for ref in refs):
                    continue
                if fragments and not any(ref.fragment_id in fragments for ref in refs):
                    continue
                if page_set and not any(ref.cell.source.original_pdf_page_no in page_set for ref in refs):
                    continue
                for ref in refs:
                    identity = cell_id(ref)
                    if (selected is not None and identity not in selected
                            and (ref.fragment_id, ref.fragment_row_index) not in selected_rows):
                        continue
                    if identity in seen:
                        continue
                    seen.add(identity)
                    cell = ref.cell
                    item = effective.get(identity, {})
                    value = cell.value
                    yuan = item.get('effective_value_yuan')
                    if yuan is not None and cell.unit_multiplier_to_yuan and (value is not None or item.get('repaired')):
                        value = Decimal(str(yuan)) / cell.unit_multiplier_to_yuan
                    if item.get('metadata', {}).get('user_cleared'):
                        value = None
                    sources.append({'cell_id': identity, 'subject': row.subject_raw,
                                    'scope': logical.scope.value, 'kind': logical.kind.value,
                                    'page': cell.source.original_pdf_page_no,
                                    'value': str(value) if value is not None else None,
                                    'unit': cell.unit.value, 'period': block.period,
                                    'column_label': cell.column_label,
                                    'source': cell.source.model_dump(mode='json')})
    return sources


def period_candidate_sources(report, effective=None, *, scope=None, kind=None):
    """Return only the cells belonging to a table missing its current period.

    Candidate cells deliberately include unknown/prior columns because those
    are the only evidence available when a report's current column was not
    confirmed.  The selection is still constrained to the requested
    statement kind and scope, so unrelated healthy main statements cannot be
    reported as suspects.
    """
    return current_sources(report, effective, scope=scope, kind=kind,
                           include_noncurrent=True)


def amount_label(source):
    value = source.get('value')
    if value is None:
        return '空白'
    try:
        text = format(Decimal(str(value)), ',f')
    except (ValueError, ArithmeticError):
        text = str(value)
    unit = source.get('unit')
    return text + (f' {unit}' if unit and unit != 'unknown' else '')


def source_label(source):
    page = f'第 {source["page"]} 页' if source.get('page') else '原 PDF 页码未确认'
    return f'“{source.get("subject") or "待确认科目"}”（{page}：{amount_label(source)}）'


def export_issue(code, message, *, scope=None, kind=None, sources=(), **details):
    sources = list({item['cell_id']: item for item in sources}.values())
    scopes = list(dict.fromkeys(item.get('scope') for item in sources if item.get('scope')))
    kinds = list(dict.fromkeys(item.get('kind') for item in sources if item.get('kind')))
    scope = scope or (scopes[0] if len(scopes) == 1 else None)
    kind = kind or (kinds[0] if len(kinds) == 1 else None)
    prefix = ' · '.join(value for value in (SCOPES.get(scope, '报表任务'),
                      KINDS.get(kind) or '、'.join(KINDS.get(k, k) for k in kinds)) if value)
    # Complete evidence remains structured; long whole-period/integrity errors
    # name a few anchors rather than flooding the diagnostic panel with a table.
    labels = list(dict.fromkeys(source_label(item) for item in sources))
    excerpt = '；'.join(labels[:6])
    if len(labels) > 6:
        excerpt += f'；另有 {len(labels) - 6} 个相关金额格（点击定位查看）'
    full = prefix + '：' + message
    if excerpt:
        full += '。涉及科目：' + excerpt
    subjects = list(dict.fromkeys(item.get('subject') for item in sources if item.get('subject')))
    return {'code': code, 'severity': 'blocking', 'scope': scope, 'kind': kind,
            'message': full, 'suspect_cells': [item['cell_id'] for item in sources],
            'subjects': subjects, 'subject': subjects[0] if len(subjects) == 1 else None,
            'original_pdf_pages': sorted({item['page'] for item in sources if item.get('page')}),
            'sources': sources, **details}


def deduplicate_issues(items):
    result, seen = [], set()
    for item in items:
        key = json.dumps([item.get('code') or item.get('rule_id'), item.get('scope'),
                          item.get('kind'), item.get('subtable'), item.get('severity'),
                          item.get('message') or item.get('description'),
                          sorted(item.get('suspect_cells') or [])], ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
