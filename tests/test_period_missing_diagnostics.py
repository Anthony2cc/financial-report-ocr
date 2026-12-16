"""PERIOD_MISSING diagnostics point only at the table lacking current data."""
from types import SimpleNamespace

import pytest

from src.logical_tables import assemble_logical_tables
from src.md_parser import Block, _parse_table
from src.phase3_input import AdapterError
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.xls_adapter import Mapper
from test_web_revalidation import _worker


def _report_with_two_statements():
    definitions = [
        (StatementKind.BALANCE_SHEET, '资产负债表', 7,
         '<table><tr><td>项目</td><td>2025年12月31日</td><td>2024年12月31日</td></tr>'
         '<tr><td>资产总计</td><td>10</td><td>8</td></tr></table>'),
        (StatementKind.INCOME_STATEMENT, '利润表', 12,
         '<table><tr><td>项目</td><td>2025年度</td><td>2024年度</td></tr>'
         '<tr><td>净利润</td><td>2</td><td>1</td></tr></table>'),
    ]
    fragments = [
        _parse_table(Block('', SourceLocation(original_pdf_page_no=page), html), kind,
                     Scope.STANDALONE, title, AmountUnit.YUAN, '元', index)
        for index, (kind, title, page, html) in enumerate(definitions, start=1)
    ]
    report = FinancialReport(markdown_file='synthetic.md', statements=fragments)
    assemble_logical_tables(report)
    return report


def test_missing_current_period_points_only_to_that_statement_candidates():
    report = _report_with_two_statements()
    balance = next(item for item in report.logical_statements
                   if item.kind == StatementKind.BALANCE_SHEET)
    for block in balance.period_blocks:
        block.period_role = 'prior'
        for column in block.columns:
            column.period_role = 'prior'
    bundle = SimpleNamespace(report=report, effective={}, run={'repair_logs': []})

    with pytest.raises(AdapterError) as caught:
        Mapper(bundle, {'aliases': {}, 'rules': [], 'equity_rows': [], 'equity_columns': []},
               'standalone')

    assert caught.value.code == 'PERIOD_MISSING'
    [issue] = caught.value.diagnostics
    assert issue['kind'] == 'balance_sheet'
    assert issue['original_pdf_pages'] == [7]
    assert issue['sources']
    assert {source['kind'] for source in issue['sources']} == {'balance_sheet'}
    assert {source['page'] for source in issue['sources']} == {7}
    assert {source['column_label'] for source in issue['sources']} == {
        '2025年12月31日', '2024年12月31日'
    }
    assert all(source['cell_id'] in issue['suspect_cells'] for source in issue['sources'])


def test_period_candidate_sources_are_scoped_to_the_requested_table():
    from src.export_diagnostics import period_candidate_sources

    report = _report_with_two_statements()
    sources = period_candidate_sources(report, scope='standalone', kind='balance_sheet')

    assert sources
    assert {source['kind'] for source in sources} == {'balance_sheet'}
    assert {source['page'] for source in sources} == {7}


@pytest.mark.parametrize('balance_period', [None, '2025-12-31'])
def test_requested_period_mismatch_does_not_blame_a_compatible_table(balance_period):
    report = _report_with_two_statements()
    balance = next(item for item in report.logical_statements
                   if item.kind == StatementKind.BALANCE_SHEET)
    income = next(item for item in report.logical_statements
                  if item.kind == StatementKind.INCOME_STATEMENT)
    next(block for block in balance.period_blocks
         if block.period_role == 'current').period = balance_period
    next(block for block in income.period_blocks
         if block.period_role == 'current').period = '2024'
    bundle = SimpleNamespace(report=report, effective={}, run={'repair_logs': []})

    with pytest.raises(AdapterError) as caught:
        Mapper(bundle, {'aliases': {}, 'rules': [], 'equity_rows': [], 'equity_columns': []},
               'standalone', period='2025')

    assert caught.value.code == 'PERIOD_MISSING'
    [issue] = caught.value.diagnostics
    assert issue['kind'] == 'income_statement'
    assert issue['original_pdf_pages'] == [12]
    assert issue['sources']
    assert {source['kind'] for source in issue['sources']} == {'income_statement'}
    assert {source['page'] for source in issue['sources']} == {12}


def test_worker_does_not_fallback_to_all_current_cells_for_period_missing(tmp_path):
    report = _report_with_two_statements()
    worker, store, _, task, prepared = _worker(tmp_path, balanced=True)
    phase1 = prepared['phase1']
    (phase1 / 'financial_report.json').write_text(report.model_dump_json())

    def missing_period(*_args, **_kwargs):
        raise AdapterError('PERIOD_MISSING', '报告期缺少主表金额列')

    worker.exporter = missing_period
    worker._execute(task, prepared)

    result, state, error = store.finished
    [issue] = [item for item in result['export_warnings'] if item['code'] == 'PERIOD_MISSING']
    assert state == 'review' and error is None
    assert issue['suspect_cells'] == []
