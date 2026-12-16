"""Original-PDF presentation and generic parsing regressions.

The WebUI is a review surface for the printed statements, not a template data
entry form.  These contracts cover physical panel order, explicit title scope,
interim stock/flow alignment and the side-by-side view without manual panels.
"""
from decimal import Decimal
from html import escape
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.md_assembly import assemble_fragments
from src.md_parser import Block, _parse_table
from src.reconciler import Graph, _Block, _Builder
from src.schema import (AmountUnit, Column, FinancialCell, FinancialReport, FinancialStatement,
                        LogicalCell, LogicalRow, LogicalStatement, PeriodBlock, Scope,
                        SourceLocation, StatementKind)
from webapp.views import _cell_id, _scope_period_selection, _statement_table

ROOT = Path(__file__).resolve().parents[1]


def block(rows, page, *, banner=None):
    head = ''
    if banner:
        head = (f'<tr><td rowspan="2" colspan="{len(rows[0])}">{escape(banner)}</td></tr>'
                '<tr></tr>')
    html = '<table>' + head + ''.join(
        '<tr>' + ''.join('<td>' + escape(str(cell)) + '</td>' for cell in row) + '</tr>'
        for row in rows) + '</table>'
    result = Block('', SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html)
    result.text = result.table_view.text
    return result


def text(value, page):
    return Block(value, SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page))


@pytest.mark.parametrize('kind', [
    StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT, StatementKind.CASH_FLOW,
])
def test_dual_panel_tables_keep_physical_panel_major_order(kind):
    rows = [['项目', '本期金额', '项目', '上期金额'],
            ['甲', '1', '丁', '4'],
            ['乙', '2', '', ''],
            ['丙', '3', '戊', '5']]
    source = block(rows, 1)
    fragment = _parse_table(source, kind, Scope.STANDALONE, '表', AmountUnit.YUAN, '元', 1)
    assert [row.subject_raw for row in fragment.rows] == ['甲', '乙', '丙', '丁', '戊']
    assert [(row.cells[0].source.table_row_index,
             row.cells[0].source.table_column_index) for row in fragment.rows] == [
        (1, 1), (2, 1), (3, 1), (1, 3), (3, 3)]
    assert all(len(row.cells) == 1 for row in fragment.rows)
    assert all(cell.source.table_index == 1 for row in fragment.rows for cell in row.cells)
    assert [cell.raw_text for row in fragment.rows for cell in row.cells] == [
        '1', '2', '3', '4', '5']


def test_explicit_parent_heading_beats_incidental_consolidated_body_text():
    rows = [['项目', '期末余额', '期初余额'],
            ['货币资金', '10', '9'], ['资产总计', '10', '9']]
    report = FinancialReport(markdown_file='synthetic',
                             expected_scopes=[Scope.CONSOLIDATED, Scope.PARENT])
    assemble_fragments(report, [
        text('合并资产负债表 单位：元', 1), block(rows, 1),
        text('母公司资产负债表 单位：元', 2),
        block(rows, 2, banner='合并资产负债表专用'),
    ], {'full_document': True}, '')
    by_page = {fragment.original_pdf_pages[0]: fragment for fragment in report.statements}
    assert by_page[1].scope == Scope.CONSOLIDATED
    assert by_page[2].scope == Scope.PARENT
    assert [row.subject_raw for row in by_page[2].rows] == ['货币资金', '资产总计']
    assert not any(issue.code == 'SCOPE_TITLE_CONFLICT' for issue in report.structural_diagnostics)


def test_unprefixed_equity_matrix_with_different_columns_closes_parent_scope():
    wide = [['项目', '行次', '本期金额', '本期金额', '本期金额'],
            ['项目', '行次', '实收资本', '少数股东权益', '所有者权益合计'],
            ['一、上年年末余额', '1', '100', '10', '110'],
            ['二、本年年初余额', '2', '100', '10', '110'],
            ['三、本年增减变动金额', '3', '5', '1', '6'],
            ['四、本年年末余额', '4', '105', '11', '116']]
    plain = [['项目', '行次', '本期金额', '本期金额'],
             ['项目', '行次', '实收资本', '所有者权益合计'],
             ['一、上年年末余额', '1', '100', '100'],
             ['二、本年年初余额', '2', '100', '100'],
             ['三、本年增减变动金额', '3', '5', '5'],
             ['四、本年年末余额', '4', '105', '105']]
    report = FinancialReport(markdown_file='synthetic',
                             expected_scopes=[Scope.CONSOLIDATED, Scope.PARENT])
    assemble_fragments(report, [
        text('合并所有者权益变动表 单位：元', 1), block(wide, 1), block(plain, 2),
    ], {'full_document': True}, '')
    assert {(fragment.scope, fragment.original_pdf_pages[0])
            for fragment in report.statements} == {
        (Scope.CONSOLIDATED, 1), (Scope.PARENT, 2)}
    parent = next(fragment for fragment in report.statements if fragment.scope == Scope.PARENT)
    assert parent.title == '所有者权益变动表'
    assert len(parent.columns) == 2


def test_interim_stock_endpoint_aligns_with_year_to_date_flow_without_period_ambiguity():
    def source(kind, period):
        return _Block('consolidated', kind, 'main', kind + period, period, 'current', [], {}, kind)

    equity = source('equity_changes', '2025-09-30')
    income = source('income_statement', '2025-01-01/2025-09-30')
    supplement = source('cash_flow_supplement', '2025-09-30')
    builder = _Builder(Graph(), {})
    builder.blocks = [equity, income, supplement]
    assert builder.matching_block(equity, 'income_statement') is income
    assert builder.matching_block(income, 'equity_changes') is equity
    assert builder.matching_block(income, 'cash_flow_supplement') is supplement

    quarter = source('cash_flow', '2025-07-01/2025-09-30')
    ytd = source('income_statement', '2025-01-01/2025-09-30')
    builder.blocks = [quarter, ytd]
    with pytest.raises(ValueError, match='无法唯一对应'):
        builder.matching_block(quarter, 'income_statement')


def _pair(subjects, *, current_value=None, prior_value=None):
    blocks, suspect_id = [], None
    for role, period, suffix in [('current', '2025-12-31', 'c'), ('prior', '2024-12-31', 'p')]:
        key = f'{role}:{period}:amount'
        rows = []
        for ordinal, (subject, kind) in enumerate(subjects):
            value = current_value if role == 'current' else prior_value
            cell = FinancialCell(raw_text='' if value is None else str(value), value=value,
                                 unit=AmountUnit.YUAN, unit_multiplier_to_yuan=Decimal(1),
                                 table_kind=StatementKind.BALANCE_SHEET, table_name='资产负债表',
                                 scope=Scope.STANDALONE, row_subject=subject,
                                 column_identifier=key,
                                 column_label='期末余额' if role == 'current' else '期初余额',
                                 source=SourceLocation(original_pdf_page_no=1),
                                 missing_reason=None if value is not None else 'blank')
            ref = LogicalCell(fragment_id='balance', fragment_row_index=ordinal,
                              semantic_column_identifier=key, cell=cell)
            rows.append(LogicalRow(row_id=f'{subject}-{suffix}', subject_raw=subject,
                                   subject_normalized=subject, row_type=kind, cells={key: ref}))
            if subject == '可疑项':
                suspect_id = _cell_id(ref)
        blocks.append(PeriodBlock(identifier=role, period=period, period_role=role,
                                  columns=[Column(identifier=key, label=cell.column_label,
                                                  matrix_column_index=0,
                                                  semantic_identifier=key)], rows=rows))
    logical = LogicalStatement(logical_statement_id='balance/logical',
                               scope=Scope.STANDALONE, kind=StatementKind.BALANCE_SHEET,
                               fragment_ids=['balance'], period_blocks=blocks)
    fragment = FinancialStatement(statement_id='balance', kind=StatementKind.BALANCE_SHEET,
                                  scope=Scope.STANDALONE, title='资产负债表',
                                  unit=AmountUnit.YUAN, original_pdf_pages=[1])
    return logical, blocks, fragment, suspect_id


def test_view_projects_current_editable_cell_without_comparative_data_or_manual_panels():
    logical, blocks, fragment, _ = _pair([('货币资金', 'account')],
                                         current_value=Decimal('10'), prior_value=Decimal('9'))
    table = _statement_table(logical, blocks, {'balance': fragment}, {}, 'main', '主表', set())
    assert [column['period_role'] for column in table['columns']] == ['current']
    row = table['rows'][0]
    cells = [row['cells'][column['id']] for column in table['columns']]
    assert [cell['editable'] for cell in cells] == [True]
    assert [cell['value'] for cell in cells] == ['10']
    assert 'period_selection_error' not in table
    assert not any(key in table for key in ('table_settings', 'mapping_targets',
                                            'manual_mappings', 'mapping_decisions'))

    script = (ROOT / 'webapp/static/app.js').read_text(encoding='utf-8')
    for removed in ('reviewSettingsHTML', 'bindReviewSettings', 'manualMappingsHTML',
                    'manual-mappings', 'mapping_targets', 'reset_tables', 'reset_mappings',
                    '归并', 'id="period"'):
        assert removed not in script


def test_scope_period_selection_ignores_prior_for_normal_two_period_statement():
    current = _Block('standalone', 'balance_sheet', 'main', 'current', '2025-12-31',
                     'current', [], {}, 'balance')
    prior = _Block('standalone', 'balance_sheet', 'main', 'prior', '2024-12-31',
                   'prior', [], {}, 'balance')
    logical = SimpleNamespace(scope=Scope.STANDALONE, kind=StatementKind.BALANCE_SHEET,
                              period_blocks=[current, prior], subtables=[])
    selected, errors = _scope_period_selection([logical])
    assert not errors
    assert selected['standalone'][('balance_sheet', 'main')] is current


def test_scope_period_selection_aligns_income_ytd_with_cash_ytd():
    income_quarter = _Block('standalone', 'income_statement', 'main', 'income-q',
                            '2025-07-01/2025-09-30', 'current', [], {}, 'income')
    income_ytd = _Block('standalone', 'income_statement', 'main', 'income-ytd',
                        '2025-01-01/2025-09-30', 'current', [], {}, 'income')
    cash_ytd = _Block('standalone', 'cash_flow', 'main', 'cash-ytd',
                      '2025-01-01/2025-09-30', 'current', [], {}, 'cash')
    logicals = [
        SimpleNamespace(scope=Scope.STANDALONE, kind=StatementKind.INCOME_STATEMENT,
                         period_blocks=[income_quarter, income_ytd], subtables=[]),
        SimpleNamespace(scope=Scope.STANDALONE, kind=StatementKind.CASH_FLOW,
                         period_blocks=[cash_ytd], subtables=[]),
    ]
    selected, errors = _scope_period_selection(logicals)
    assert not errors
    assert selected['standalone'][('income_statement', 'main')] is income_ytd
    assert selected['standalone'][('cash_flow', 'main')] is cash_ytd


def test_folding_skips_totals_sections_suspects_and_repaired_rows():
    subjects = [('流动资产:', 'section')]
    subjects += [(f'空项{index:02d}', 'account') for index in range(12)]
    subjects += [('可疑项', 'account'), ('资产总计', 'account')]
    logical, blocks, fragment, suspect_id = _pair(subjects)
    table = _statement_table(logical, blocks, {'balance': fragment}, {}, 'main', '主表',
                             {suspect_id})
    assert table['fold_count'] == 12
    assert table['fold_default'] is True
    folded = {row['subject'] for row in table['rows'] if row.get('folded')}
    assert folded == {f'空项{index:02d}' for index in range(12)}
    assert {'可疑项', '资产总计', '流动资产:'}.isdisjoint(folded)
