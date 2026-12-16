"""Classify missing titles without mistaking blank template columns for scope."""
from copy import deepcopy

import pytest

from src.md_assembly import assemble_fragments
from src.md_parser import Block, _classify, _equity_minority_evidence, _make_columns, _scope, detect_unit
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.table_signatures import main_table_signatures
from src.table_structure import terminal_observed


KINDS = ("balance_sheet", "income_statement", "cash_flow", "equity_changes")


def block(rows, page=10):
    html = '<table>' + ''.join('<tr>' + ''.join(f'<td>{value}</td>' for value in row)
                              + '</tr>' for row in rows) + '</table>'
    result = Block('', SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html)
    result.text = result.table_view.text
    return result


def equity_rows(minority='', *, period='本年金额', ordinal='13'):
    return [
        ['项目', '行次', period, period, period, period, period],
        ['项目', '行次', '实收资本(或股本)', '资本公积', '未分配利润', '少数股东权益', '所有者权益合计'],
        ['栏次', '—', '1', '5', '11', ordinal, '14'],
        ['一、上年年末余额', '1', '100', '20', '30', minority, '150'],
        ['二、本年年初余额', '5', '100', '20', '30', minority, '150'],
        ['三、本年增减变动金额(减少以“-”号填列)', '6', '0', '0', '10', '', '10'],
        ['(一)综合收益总额', '7', '0', '0', '10', '', '10'],
        ['(二)所有者投入和减少资本', '8', '', '', '', '', ''],
        ['(三)利润分配', '16', '', '', '', '', ''],
        ['四、本年年末余额', '33', '100', '20', '40', minority, '160'],
    ]


def assemble(blocks, scopes=('standalone',)):
    pages = sorted({b.source.original_pdf_page_no for b in blocks})
    manifest = {
        'statements': [{'kind': kind, 'scope': scope, 'core_pages': pages,
                        'buffered_pages': pages, 'source': 'manual_group'}
                       for scope in scopes for kind in KINDS],
        'user_page_config': {'individual_scope': scopes == ('standalone',)},
    }
    report = FinancialReport(markdown_file='synthetic')
    assemble_fragments(report, blocks, manifest, '金额单位：元')
    return report


@pytest.mark.parametrize('minority', ['', '—', '0', '0.00', '-0.00', 'unreadable'])
def test_single_company_blank_template_minority_column_does_not_change_scope(minority):
    source = block(equity_rows(minority))
    assert not _equity_minority_evidence(source)
    report = assemble([source])
    assert report.coverage() == {'standalone': ['equity_changes']}
    assert not report.structural_diagnostics
    fragment = report.statements[0]
    assert fragment.original_pdf_pages == [10]
    assert not any(row.subject_normalized == '栏次' for row in fragment.rows)
    assert any('表内字段组合' in warning for warning in fragment.extraction_warnings)


@pytest.mark.parametrize('minority', ['25.00', '-25.00', '(25.00)'])
def test_real_minority_amount_disambiguates_overlapping_consolidated_parent_ranges(minority):
    source = block(equity_rows(minority))
    report = assemble([source], ('consolidated', 'parent'))
    assert report.coverage() == {'consolidated': ['equity_changes']}
    assert not report.structural_diagnostics
    assert any('正文少数股东权益金额' in warning for warning in report.statements[0].extraction_warnings)


def test_single_mode_excludes_genuine_consolidated_equity_without_relabeling():
    source = block(equity_rows('25'))
    report = assemble([source])
    assert not report.statements
    retained = next(item for item in report.excluded_tables if '仅提取非合并' in item.reason)
    assert retained.raw_table_html == source.table_html
    assert retained.source.original_pdf_page_no == 10
    assert '>25<' in retained.raw_table_html


def test_empty_minority_column_cannot_choose_parent_in_overlapping_ranges():
    report = assemble([block(equity_rows())], ('consolidated', 'parent'))
    assert report.statements[0].scope == Scope.UNKNOWN
    assert report.statements[0].rows


def test_explicit_consolidated_title_works_with_zero_minority_interest():
    source = block(equity_rows('0'))
    title = Block('合并所有者权益变动表', source.source)
    report = assemble([title, source], ('consolidated', 'parent'))
    assert report.coverage() == {'consolidated': ['equity_changes']}


def test_current_and_comparative_titleless_equity_are_retained_on_adjacent_pages():
    report = assemble([block(equity_rows(), 10),
                       block(equity_rows(period='上年金额', ordinal='27'), 11)])
    assert len(report.statements) == 2
    assert report.coverage() == {'standalone': ['equity_changes']}
    assert report.statements[0].columns[0].period_role == 'current'
    assert report.statements[1].columns[0].period_role == 'prior'
    assert not report.structural_diagnostics


@pytest.mark.parametrize('kind,labels', [
    ('balance_sheet', ['流动资产', '货币资金', '资产总计']),
    ('balance_sheet', ['流动负债', '应付账款', '负债合计', '所有者权益合计', '负债和所有者权益总计']),
    ('income_statement', ['营业总收入', '营业总成本', '营业利润', '利润总额', '净利润(净亏损以“-”号填列)']),
    ('income_statement', ['主营业务收入', '主营业务成本', '营业利润', '利润总额', '净利润']),
    ('cash_flow', ['经营活动产生的现金流量净额', '投资活动产生的现金流量净额',
                   '筹资活动产生的现金流量净额', '现金及现金等价物净增加额']),
])
def test_other_titleless_primary_statements_use_distinct_row_groups(kind, labels):
    source = block([['项目', '本期金额', '上期金额']] + [[label, '100', '90'] for label in labels])
    report = assemble([source])
    assert report.coverage() == {'standalone': [kind]}


@pytest.mark.parametrize('rows', [
    [['项目', '期末余额', '期初余额'], ['实收资本', '100', '90'], ['资本公积', '20', '10'],
     ['未分配利润', '30', '20'], ['少数股东权益', '5', '4'], ['所有者权益合计', '155', '124']],
    [['被投资单位', '期初余额', '本期增减变动', '其他综合收益', '期末余额'],
     ['某公司', '100', '10', '5', '115']],
    [['项目', '本期金额', '上期金额'], ['净利润', '100', '90'], ['固定资产折旧', '10', '9'],
     ['经营活动产生的现金流量净额', '110', '99'], ['现金及现金等价物净增加额', '100', '80']],
])
def test_shared_account_names_and_investment_notes_are_not_primary_signatures(rows):
    assert not main_table_signatures(rows)
    report = assemble([block(rows)])
    assert not report.statements


def test_mixed_primary_row_signatures_are_not_resolved_arbitrarily():
    rows = [['项目', '本期金额'], ['流动资产', '100'], ['资产总计', '100'],
            ['营业收入', '100'], ['营业利润', '10'], ['利润总额', '10'], ['净利润', '10']]
    assert len(main_table_signatures(rows)) == 2
    report = assemble([block(rows)])
    assert not report.statements
    assert any(issue.code == 'UNRESOLVED_GROUP_TABLE' for issue in report.structural_diagnostics)


def test_ambiguous_spanning_minority_header_does_not_prove_scope():
    rows = deepcopy(equity_rows('25'))
    rows[1][4] = '少数股东权益'  # A damaged colspan covers two monetary slots.
    assert not _equity_minority_evidence(block(rows))


def test_consecutive_equity_row_numbers_override_noisy_header_text():
    matrix = [
        ['项目', '会计', '本年金额', '上年金额'],
        ['', '', '实收资本', '实收资本'],
        ['栏次', '', '1', '1'],
        ['一、上年年末余额', '1', '100', '90'],
        ['二、本年年初余额', '2', '100', '90'],
        ['三、本年增减变动金额', '3', '10', '0'],
        ['四、本年年末余额', '4', '110', '90'],
    ]

    columns, _, _ = _make_columns(matrix, 3, StatementKind.EQUITY_CHANGES)

    assert [column.matrix_column_index for column in columns] == [2, 3]
    assert [column.period_role for column in columns] == ['current', 'prior']


@pytest.mark.parametrize('kind', [StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT,
                                  StatementKind.CASH_FLOW])
def test_two_amount_columns_default_to_current_prior_with_explicit_review_evidence(kind):
    matrix = [['项目', '金额', '金额'], ['货币资金', '100', '90']]

    columns, _, _ = _make_columns(matrix, 1, kind)

    assert [column.period_role for column in columns] == ['current', 'prior']
    assert [column.role for column in columns] == (['ending', 'opening'] if kind == StatementKind.BALANCE_SHEET
                                                  else ['current', 'prior'])
    assert all(any('DEFAULT_TWO_COLUMNS:' in evidence for evidence in column.period_evidence) for column in columns)
    assert all(column.period is None for column in columns)  # No invented dates.
    assert not any(column.period_inferred for column in columns)


@pytest.mark.parametrize('count', [1, 3])
def test_default_period_roles_do_not_guess_other_amount_column_counts(count):
    matrix = [['项目'] + ['金额'] * count, ['货币资金'] + ['100'] * count]
    columns, _, _ = _make_columns(matrix, 1, StatementKind.BALANCE_SHEET)
    assert [column.period_role for column in columns] == ['unknown'] * count


def test_two_equity_components_are_not_two_reporting_periods():
    matrix = [['项目', '股本', '资本公积'], ['上年年末余额', '100', '20']]
    columns, _, _ = _make_columns(matrix, 1, StatementKind.EQUITY_CHANGES)
    assert [column.period_role for column in columns] == ['unknown', 'unknown']
    assert all(column.period_inferred for column in columns)


def test_cash_flow_terminal_accepts_decrease_parenthetical_used_in_annual_reports():
    assert terminal_observed('cash_flow', ['现金及现金等价物净增加/(减少)额'])
    assert terminal_observed('cash_flow', ['现金及现金等价物净增加（减少）额'])


def test_equity_terminal_accepts_generic_period_end_balance_label():
    assert terminal_observed('equity_changes', ['期末余额'])


def test_equity_change_situation_title_identifies_kind_and_scope():
    title = '合并股东权益变动情况表'

    assert _classify(title) == StatementKind.EQUITY_CHANGES
    assert _scope(title) == Scope.CONSOLIDATED


def test_income_statement_terminal_accepts_net_loss():
    assert terminal_observed('income_statement', ['净亏损'])


@pytest.mark.parametrize('evidence, expected', [
    ({'10': {'unit': '元', 'raw_text': '金额单位元', 'source': 'local_ocr'}}, AmountUnit.YUAN),
    ({}, AmountUnit.UNKNOWN),
])
def test_unit_ocr_evidence_is_used_only_when_explicit(evidence, expected):
    source = block([
        ['合并资产负债表'],
        ['项目', '期末余额', '年初余额'],
        ['货币资金', '100', '90'],
        ['资产总计', '100', '90'],
    ])
    report = FinancialReport(markdown_file='synthetic')
    manifest = {'full_document': True, 'unit_ocr_evidence': evidence}

    assemble_fragments(report, [source], manifest, '')

    assert report.statements
    assert report.statements[0].unit == expected
    assert all(cell.unit == expected for row in report.statements[0].rows for cell in row.cells)


@pytest.mark.parametrize(('text', 'expected'), [
    ('金额单位；元', AmountUnit.YUAN),
    ('单位为人民币千元', AmountUnit.THOUSAND_YUAN),
    ('计量单位: 万元', AmountUnit.TEN_THOUSAND_YUAN),
    ('金额单位：元；金额单位：万元', AmountUnit.UNKNOWN),
])
def test_unit_detection_accepts_ocr_punctuation_and_rejects_conflicts(text, expected):
    assert detect_unit(text)[0] == expected


def test_missing_scope_evidence_stays_unresolved_without_a_selection_manifest():
    source = block([
        ['项目', '本期金额', '上期金额'],
        ['流动资产', '', ''],
        ['货币资金', '100', '90'],
        ['资产总计', '100', '90'],
    ])
    report = FinancialReport(markdown_file='synthetic')

    assemble_fragments(report, [source], {}, '')

    assert report.coverage() == {'unknown': ['balance_sheet']}


def test_unlabeled_equity_amount_inherits_only_a_unique_table_period_role():
    matrix = [
        ['项目', '', '本期金额', '本期金额'],
        ['', '', '实收资本', '资本公积'],
        ['栏次', '', '1', '2'],
        ['一、上年年末余额', '100', '100', '20'],
        ['二、本年年初余额', '100', '100', '20'],
        ['三、本年增减变动金额', '10', '10', '0'],
        ['四、本年年末余额', '110', '110', '20'],
    ]

    columns, _, _ = _make_columns(matrix, 3, StatementKind.EQUITY_CHANGES)
    unlabeled = next(column for column in columns if column.matrix_column_index == 1)

    assert unlabeled.period_role == 'current'
    assert unlabeled.period is None
    assert not unlabeled.period_inferred
    assert any('本期金额' in evidence for evidence in unlabeled.period_evidence)


def test_unlabeled_equity_amount_stays_unresolved_across_multiple_period_groups():
    matrix = [
        ['项目', '', '本期金额', '上期金额', '上期金额'],
        ['', '', '实收资本', '实收资本', '资本公积'],
        ['栏次', '', '1', '1', '2'],
        ['一、上年年末余额', '100', '100', '90', '20'],
        ['二、本年年初余额', '100', '100', '90', '20'],
        ['三、本年增减变动金额', '10', '10', '0', '0'],
        ['四、本年年末余额', '110', '110', '90', '20'],
    ]

    columns, _, _ = _make_columns(matrix, 3, StatementKind.EQUITY_CHANGES)
    unlabeled = next(column for column in columns if column.matrix_column_index == 1)

    assert unlabeled.period_role == 'unknown'
    assert unlabeled.period is None
    assert not unlabeled.period_evidence


def test_ambiguous_signatures_cannot_inherit_incomplete_previous_statement():
    header = ['项目', '本期金额', '上期金额']
    first = block([header, ['流动资产', '100', '90'], ['资产总计', '100', '90']], 9)
    mixed = block([header, ['流动资产', '100', '90'], ['资产总计', '100', '90'],
                   ['营业收入', '100', '90'], ['营业利润', '10', '9'],
                   ['利润总额', '10', '9'], ['净利润', '10', '9']], 10)
    report = assemble([first, mixed])
    assert len(report.statements) == 1
    assert any(issue.code == 'UNRESOLVED_GROUP_TABLE' and issue.original_pdf_pages == [10]
               for issue in report.structural_diagnostics)


def test_unique_equity_signature_admits_first_page_before_its_terminal_row():
    first = block([['项目', '本年金额', '本年金额'], ['', '股本', '资本公积'],
                   ['期初余额', '100', '20'], ['本期增减变动金额', '10', '5'],
                   ['所有者投入和减少资本', '10', '5']], 10)
    report = assemble([first])
    assert report.coverage() == {'standalone': ['equity_changes']}
    assert not report.statements[0].terminal_observed


def test_numeric_column_ordinals_are_not_minority_interest_and_source_indices_survive():
    source = block(equity_rows())
    assert not _equity_minority_evidence(source)
    # The financial row coordinate still belongs to the original matrix.
    report = assemble([source])
    cell = report.statements[0].rows[0].cells[0]
    assert cell.source.table_row_index == 3
    assert cell.source.table_column_index == 2
