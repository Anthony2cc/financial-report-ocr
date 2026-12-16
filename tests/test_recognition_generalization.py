"""Recognition retains source tables independently of supported statement styles."""
import io
import json
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from src.acceptance import assess_report
from src.expectations import derive_expectations
from src.md_parser import parse_document
from src.mineru_client import MinerUClient
from src.ocr_retry import _usable_table
from src.schema import Scope


def table(rows):
    return '<table>' + ''.join('<tr>' + ''.join('<td>' + str(cell) + '</td>' for cell in row)
                              + '</tr>' for row in rows) + '</table>'


def parse(tmp_path, body, *, heading='单体利润表 单位：元', content=None, layout=None,
          manifest=None, page_map=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    md = tmp_path / 'full.md'
    md.write_text('<!-- Page 1 -->\n' + heading + '\n' + body)
    mapping = tmp_path / 'page_map.json'
    mapping.write_text(json.dumps(page_map if page_map is not None else {'1': 1}))
    config = tmp_path / 'selection.json'
    config.write_text(json.dumps(manifest if manifest is not None else {'full_document': True}))
    content_path = None
    if content is not None:
        content_path = tmp_path / 'content_list.json'
        content_path.write_text(content if isinstance(content, str) else json.dumps(content))
    layout_path = None
    if layout is not None:
        layout_path = tmp_path / 'layout.json'
        layout_path.write_text(layout if isinstance(layout, str) else json.dumps(layout))
    return parse_document(md, mapping, content_path, config, layout_path=layout_path)


def test_unfamiliar_rows_and_tail_pass_without_four_statement_inventory(tmp_path):
    report = parse(tmp_path, table([['指标名称', '本期金额', '上期金额'],
                                   ['业务结算收益', 80, 70], ['结转金额', 20, 10]]))
    assert [row.subject_normalized for row in report.statements[0].rows] == ['业务结算收益', '结转金额']
    quality = assess_report(report, {'full_document': True})
    assert quality['recognition_pass'] and quality['phase2_ready']
    assert report.expected_statement_keys == []
    assert any(item['code'] == 'TABLE_END_UNRECOGNIZED' for item in quality['recognition_warnings'])


def test_leading_ordinal_and_alternative_label_header(tmp_path):
    report = parse(tmp_path, table([['序号', '指标名称', '本期金额'],
                                   [1, '业务结算收益', 80], [2, '结转金额', 20]]))
    statement = report.statements[0]
    assert [row.subject_normalized for row in statement.rows] == ['业务结算收益', '结转金额']
    assert [row.cells[0].value for row in statement.rows] == [Decimal(80), Decimal(20)]
    assert [row.cells[0].source.table_column_index for row in statement.rows] == [2, 2]


def test_additional_measures_in_the_same_period_keep_distinct_columns(tmp_path):
    report = parse(tmp_path, table([['指标', '本期账面金额', '本期调整金额'],
                                   ['业务结算收益', 80, 20]]))
    row = report.logical_statements[0].period_blocks[0].rows[0]
    assert len(row.cells) == 2
    assert {cell.cell.value for cell in row.cells.values()} == {Decimal(80), Decimal(20)}
    assert not any(item.code == 'AMBIGUOUS_COLUMN' for item in report.structural_diagnostics)
    assert assess_report(report, {})['phase2_ready']


def test_unknown_table_retains_grid_and_source(tmp_path):
    body = table([['自定义栏目', '年度观测数'], ['特殊业务', 37]])
    report = parse(tmp_path, body, heading='财务数据摘录')
    assert not report.statements
    candidate = report.excluded_tables[0]
    assert candidate.raw_table_html == body
    assert candidate.raw_cells == [['自定义栏目', '年度观测数'], ['特殊业务', '37']]
    assert candidate.source.original_pdf_page_no == 1
    assert assess_report(report, {})['recognition_pass']


@pytest.mark.parametrize('layout', [{'pdf_info': [{'page_idx': 0}]}, '{broken json', {}])
def test_optional_layout_failure_uses_content_list(tmp_path, layout):
    body = table([['项目', '本期金额'], ['自定义收益', 37]])
    content = {'pages': [{'page_idx': 0, 'blocks': [
        {'type': 'text', 'text': '单体利润表 单位：元'},
        {'type': 'table', 'table_body': body}]}]}
    report = parse(tmp_path, body, content=content, layout=layout)
    assert report.statements[0].rows[0].cells[0].value == Decimal(37)
    assert report.statements[0].rows[0].cells[0].source.original_pdf_page_no == 1


def test_invalid_content_list_uses_paged_markdown(tmp_path):
    report = parse(tmp_path, table([['项目', '本期金额'], ['自定义收益', 37]]), content='{broken')
    assert report.statements[0].rows[0].cells[0].value == Decimal(37)
    assert report.statements[0].original_pdf_pages == [1]


def test_partial_layout_keeps_an_unrepresented_table_on_same_page(tmp_path):
    first = table([['项目', '本期金额'], ['业务收益', 37]])
    second = table([['项目', '本期金额'], ['另一业务', 19]])
    content = [
        {'page_idx': 0, 'type': 'text', 'text': '单体利润表 单位：元'},
        {'page_idx': 0, 'type': 'table', 'table_body': first, 'bbox': [0, 0, 100, 100]},
        {'page_idx': 0, 'type': 'table', 'table_body': second, 'bbox': [0, 200, 100, 300]},
    ]
    layout = {'pdf_info': [{'page_idx': 0, 'page_size': [100, 400], 'preproc_blocks': [
        {'type': 'table', 'html': first, 'bbox': [0, 1, 100, 100]}]}]}
    report = parse(tmp_path, first + second, content=content, layout=layout)
    assert [row.subject_normalized for fragment in report.statements for row in fragment.rows] == ['业务收益', '另一业务']


def test_all_html_tables_in_one_provider_block_are_parsed(tmp_path):
    first = table([['项目', '本期金额'], ['业务收益', 37]])
    second = table([['项目', '本期金额'], ['另一业务', 19]])
    content = [{'page_idx': 0, 'type': 'text', 'text': '单体利润表 单位：元'},
               {'page_idx': 0, 'type': 'table', 'table_body': first + second}]
    report = parse(tmp_path, first + second, content=content)
    assert [row.cells[0].value for fragment in report.statements for row in fragment.rows] == [Decimal(37), Decimal(19)]


def test_missing_page_map_retains_table_without_fabricating_physical_page(tmp_path):
    body = table([['项目', '本期金额'], ['自定义收益', 37]])
    content = [{'page_idx': 8, 'type': 'text', 'text': '单体利润表 单位：元'},
               {'page_idx': 8, 'type': 'table', 'table_body': body}]
    report = parse(tmp_path, body, content=content, page_map={})
    cell = report.statements[0].rows[0].cells[0]
    assert cell.value == Decimal(37)
    assert cell.source.sub_pdf_page_no == 9 and cell.source.original_pdf_page_no is None
    quality = assess_report(report, {})
    assert quality['recognition_pass'] and quality['phase2_ready']
    assert not any(item['code'] == 'PAGE_PROVENANCE_UNRESOLVED' for item in quality['structural_blockers'])


def test_note_heading_and_note_column_do_not_veto_table_title(tmp_path):
    body = table([['项目', '客户名称', '本期金额'], ['业务收益', '甲方', 37]])
    report = parse(tmp_path, body, heading='一、财务报表附注\n单体利润表 单位：元')
    assert report.statements
    assert any(cell.value == Decimal(37) for row in report.statements[0].rows for cell in row.cells)


def test_manual_single_statement_accepts_unrecognized_title_and_blank_range_pages(tmp_path):
    body = table([['计量项目', '本期金额'], ['特殊业务净额', 37]])
    manifest = {'statements': [{'scope': 'standalone', 'kind': 'income_statement', 'source': 'manual',
                               'core_pages': [1, 2], 'buffered_pages': [1, 2]}],
                'user_page_config': {'statements': [{'scope': 'standalone', 'kind': 'income_statement', 'pages': '1-2'}]}}
    report = parse(tmp_path, body, heading='本机构经营成果 单位：元', manifest=manifest)
    assert report.statements[0].rows[0].subject_normalized == '特殊业务净额'
    quality = assess_report(report, manifest)
    assert quality['phase2_ready']
    assert any(item['code'] == 'UNRESOLVED_CORE_PAGE' for item in quality['recognition_warnings'])


def test_auto_single_statement_has_no_three_scope_page_requirement(tmp_path):
    body = table([['指标', '本期金额'], ['业务净额', 37]])
    candidates = [{'scope': scope, 'kind': 'income_statement', 'source': 'auto_manual',
                   'core_pages': [1, 2], 'buffered_pages': [1, 2]}
                  for scope in ('standalone', 'parent', 'consolidated')]
    report = parse(tmp_path, body, manifest={'statements': candidates,
        'user_page_config': {'auto_statements': [{'kind': 'income_statement', 'pages': '1-2'}]}})
    assert report.statements[0].scope == Scope.STANDALONE
    assert not any(item.code == 'UNRESOLVED_CORE_PAGE' for item in report.structural_diagnostics)


def test_compact_integer_only_table_is_usable_retry_output():
    assert _usable_table(table([['项目', '本期金额'], ['业务收益', 37]]), ['income_statement'])


def test_diagnostic_text_is_not_reinterpreted_as_a_blocker(tmp_path):
    report = parse(tmp_path, table([['项目', '本期金额'], ['业务收益', 37]]))
    report.diagnostics.append('结构说明，附注未确认，标题冲突已保留原文')
    assert assess_report(report, {})['phase2_ready']


def test_scope_hint_does_not_require_all_four_main_statements():
    assert derive_expectations({'expected_scopes': ['consolidated']})['expected_statement_keys'] == []
    assert derive_expectations({'statements': [{'scope': 'parent', 'kind': 'income_statement', 'pages': '2'}]})[
        'expected_statement_keys'] == ['parent/income_statement']


@pytest.mark.parametrize('files', [
    {'full.md': '单体利润表\n' + table([['项目', '本期金额'], ['业务收益', 37]])},
    {'content_list.json': json.dumps({'content_list': [{'type': 'table', 'page_idx': 0,
        'table_body': table([['项目', '本期金额'], ['业务收益', 37]])}]})},
])
def test_mineru_bundle_and_cache_allow_optional_export_files(tmp_path, files):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as zipped:
        for name, data in files.items():
            zipped.writestr(name, data)
    client = MinerUClient(cache_dir=tmp_path)
    checksums = client._extract(archive.getvalue(), tmp_path)
    (tmp_path / 'metadata.json').write_text(json.dumps({
        'pdf_sha256': 'test', 'options': client.options, 'artifact_sha256': checksums}))
    result = client._cached(tmp_path, 'test')
    assert result is not None and result.markdown_path.read_text()
    assert result.layout_path is None


def test_note_heading_does_not_promote_cashflow_details_to_main_statement(tmp_path):
    body = table([['项目', '本期金额'], ['政府补贴', 80], ['合计', 80]])
    report = parse(tmp_path, body, heading='46、现金流量表项目\n（1）收到的其他与经营活动有关的现金 单位：元')
    assert not report.statements
    assert report.excluded_tables[0].raw_cells[-1] == ['合计', '80']


def test_single_amount_column_uses_explicit_table_period(tmp_path):
    body = table([['科目名称', '金额'], ['自定义业务收益', 80]])
    report = parse(tmp_path, body, heading='单体利润表\n2025年度\n单位：元')
    assert report.statements[0].columns[0].period == '2025'
    assert report.statements[0].columns[0].period_role == 'current'
    assert assess_report(report, {})['phase2_ready']


def test_amount_columns_may_precede_the_subject(tmp_path):
    body = table([['本期金额', '指标名称'], [80, '自定义业务收益']])
    report = parse(tmp_path, body)
    row = report.statements[0].rows[0]
    assert row.subject_normalized == '自定义业务收益'
    assert row.cells[0].value == Decimal(80)
    assert row.cells[0].source.table_column_index == 0


def test_descriptive_column_does_not_replace_subject(tmp_path):
    body = table([['指标名称', '业务说明', '本期金额'], ['业务收益', '年度结算', 80]])
    report = parse(tmp_path, body)
    row = report.statements[0].rows[0]
    assert row.subject_normalized == '业务收益'
    assert row.note_reference == '年度结算'
    assert row.cells[0].value == Decimal(80)


def test_unrecognized_tables_are_visible_through_normal_detail_endpoint(tmp_path):
    import fitz
    from fastapi.testclient import TestClient
    from webapp.app import create_app
    from webapp.config import Settings
    from webapp.store import Store
    settings = Settings(data=tmp_path / 'web', cache=tmp_path / 'cache', offline=True)
    directory = settings.data / 'jobs' / ('a' * 32)
    phase1 = directory / 'phase1'
    body = table([['自定义栏目', '观测数'], ['<script>alert(1)</script>', 37]])
    report = parse(phase1, body, heading='财务数据摘录')
    (phase1 / 'financial_report.json').write_text(report.model_dump_json())
    (phase1 / 'run_summary.json').write_text(json.dumps(assess_report(report, {})))
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(directory / 'source.pdf')
    store = Store(settings.data)
    store.create_many([{'id': 'a' * 32, 'filename': 'sample.pdf', 'pdf_sha256': 'test',
                        'config': {'ui': {}, 'page_config': {}}}])
    store.start_waiting()
    task = store.claim()
    store.stage(task, 'ocr', '完成', phase1)
    store.finish(task, {'phase1': str(phase1), 'workbooks': []}, 'review')
    app = create_app(settings, start_worker=False)
    with TestClient(app) as client:
        response = client.get('/api/jobs/' + 'a' * 32)
        assert response.status_code == 200
        data = response.json()
        assert data['retained_tables'][0]['rows'][-1][-1] == '37'
        assert data['retained_tables'][0]['source']['original_pdf_page_no'] == 1
        assert data['job']['state'] == 'review'


def test_full_document_result_is_accepted_at_calibration_entry(tmp_path):
    import fitz
    from scripts.self_evolve import load_admitted_report
    from src.mineru_client import file_sha256
    source = tmp_path / 'source.pdf'
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(source)
    digest = file_sha256(source)
    manifest = {'full_document': True, 'source_pdf': str(source), 'source_sha256': digest}
    report = parse(tmp_path, table([['项目', '本期金额'], ['业务收益', 37]]), manifest=manifest)
    path = tmp_path / 'financial_report.json'
    path.write_text(report.model_dump_json())
    (tmp_path / 'run_summary.json').write_text(json.dumps({
        'financial_report_path': str(path), 'pdf_sha256': digest, 'content_list_path': None}))
    accepted, registration = load_admitted_report(path)
    assert accepted.statements[0].rows[0].cells[0].value == Decimal(37)
    assert registration['source_pdf'] == str(source)
    assert 'selected_pdf_sha256' not in registration
    from src.reconciler import build_graph
    graph = build_graph(accepted, Path(__file__).resolve().parents[1] / 'rules')
    assert not any(item['rule_id'].startswith('input.') and item.get('status') == 'blocked'
                   for item in graph.skipped)


@pytest.mark.parametrize('previous,states', [
    ({'failed': True, 'batch_id': 'old', 'uploaded': True}, []),
    ({'batch_id': 'old', 'uploaded': False}, [{'state': 'waiting-file'}]),
])
def test_retry_resubmits_failed_or_incomplete_remote_task(tmp_path, previous, states):
    from test_processing_progress import Transport, blank_pdf, completed
    from src.mineru_client import file_sha256
    pdf = blank_pdf(tmp_path / 'source.pdf', count=1)
    transport = Transport(states + [completed()])
    client = MinerUClient('test-token', cache_dir=tmp_path / 'cache', session=transport)
    directory = client.cache_dir / file_sha256(pdf) / client.options_hash
    directory.mkdir(parents=True)
    (directory / 'task.json').write_text(json.dumps(previous))
    result = client.parse(pdf)
    assert result.markdown_path.is_file()
    assert len(list(directory.glob('task-*.json'))) == 1
    assert sum(method == 'POST' for method, _, _ in transport.calls) == 1


def test_real_amount_resembling_year_is_not_consumed_as_a_header(tmp_path):
    report = parse(tmp_path, table([['指标名称', '本期金额'], ['业务收益', 2025], ['调整额', 10]]))
    assert report.statements[0].rows[0].cells[0].value == Decimal(2025)


def test_subject_named_like_header_is_preserved_when_it_has_amounts(tmp_path):
    report = parse(tmp_path, table([['项目', '本期金额'], ['资产', 80], ['净额', 10]]), heading='单体资产负债表 单位：元')
    assert report.statements[0].rows[0].subject_normalized == '资产'
    assert report.statements[0].rows[0].cells[0].value == Decimal(80)


def test_html_spans_are_not_silently_clipped_to_one_hundred():
    from src.md_parser import expand_html_table
    body = '<table><tr><td rowspan="101">分类</td><td>金额</td></tr>'
    body += '<tr><td>1</td></tr>' * 100 + '</table>'
    assert expand_html_table(body)[100] == ['分类', '1']
    assert len(expand_html_table('<table><tr><td colspan="101">年度</td></tr></table>')[0]) == 101


@pytest.mark.parametrize('unit,multiplier', [('百万元', '1000000'), ('亿元', '100000000')])
def test_printed_large_units_keep_original_amounts(tmp_path, unit, multiplier):
    report = parse(tmp_path, table([['项目', '本期金额'], ['业务收益', 37]]), heading='单体利润表 单位：' + unit)
    cell = report.statements[0].rows[0].cells[0]
    assert cell.value == Decimal(37) and cell.unit_multiplier_to_yuan == Decimal(multiplier)


def test_page_layout_does_not_hide_different_rows_with_the_same_values(tmp_path):
    first = table([['项目', '本期金额'], ['甲业务', 10], ['乙业务', 20]])
    second = table([['项目', '本期金额'], ['甲业务', 20], ['乙业务', 10]])
    content = [{'page_idx': 0, 'type': 'text', 'text': '单体利润表 单位：元'},
               {'page_idx': 0, 'type': 'table', 'table_body': second}]
    layout = {'pdf_info': [{'page_idx': 0, 'preproc_blocks': [{'type': 'table', 'html': first}]}]}
    report = parse(tmp_path, second, content=content, layout=layout)
    assert {row.cells[0].value for fragment in report.statements for row in fragment.rows
            if row.subject_normalized == '甲业务'} == {Decimal(10), Decimal(20)}


def test_unpaged_markdown_tables_missing_from_layout_remain_visible(tmp_path):
    from src.md_parser import parse_document
    body = table([['项目', '本期金额'], ['业务收益', 37]])
    other = table([['未知栏目', '数值'], ['特殊项目', 99]])
    report = parse(tmp_path, body, content=[
        {'page_idx': 0, 'type': 'text', 'text': '单体利润表 单位：元'},
        {'page_idx': 0, 'type': 'table', 'table_body': body}])
    (tmp_path / 'full.md').write_text(body + '\n' + other)
    report = parse_document(tmp_path / 'full.md', tmp_path / 'page_map.json',
                            tmp_path / 'content_list.json', tmp_path / 'selection.json')
    assert len(report.statements) == 1
    assert report.excluded_tables[0].raw_table_html == other
    assert report.excluded_tables[0].source.original_pdf_page_no is None


def test_ordinary_headerless_continuation_inherits_confirmed_period(tmp_path):
    body = table([['项目', '本期金额', '上期金额'], ['业务收益', 37, 20]])
    continuation = table([['业务调整', 5, 3]])
    content = [
        {'page_idx': 0, 'type': 'text', 'text': '单体利润表 单位：元'},
        {'page_idx': 0, 'type': 'table', 'table_body': body},
        {'page_idx': 1, 'type': 'table', 'table_body': continuation},
    ]
    report = parse(tmp_path, body, content=content, page_map={'1': 1, '2': 2})
    assert len(report.statements) == 2
    assert report.statements[1].continuation_of == report.statements[0].statement_id
    assert [column.period_role for column in report.statements[1].columns] == ['current', 'prior']
    assert assess_report(report, {})['phase2_ready']
