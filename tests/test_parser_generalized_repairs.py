import json
from decimal import Decimal
from html import escape
from pathlib import Path

import pytest

from src.md_parser import Block, _header_boundary, _parse_table
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.subject_corrections import repair_subjects
from src.xls_adapter import Mapper, normalize


ROOT = Path(__file__).resolve().parents[1]


def parse_fragment(table_html, kind):
    block = Block('', SourceLocation(original_pdf_page_no=3), table_html)
    return _parse_table(block, kind, Scope.STANDALONE, kind.value, AmountUnit.YUAN, '元', 1)


def test_single_scope_subject_correction_uses_punctuated_canonical_display():
    original = '分配股利、利润或偿付利息支付的现全'
    subjects = ['偿还债务支付的现金', original, '支付其他与筹资活动有关的现金']
    table_html = '<table><tr><td>项目</td><td>2025年度</td><td>2024年度</td></tr>' + ''.join(
        '<tr><td>' + escape(subject) + '</td><td>10.25</td><td>9.50</td></tr>'
        for subject in subjects) + '</table>'
    fragment = parse_fragment(table_html, StatementKind.CASH_FLOW)
    report = FinancialReport(markdown_file='synthetic.md', statements=[fragment])
    before = [cell.model_dump(exclude={'row_subject'}) for row in fragment.rows for cell in row.cells]

    assert repair_subjects(report) == 1

    corrected = fragment.rows[1]
    assert corrected.subject_raw == '分配股利、利润或偿付利息支付的现金'
    assert corrected.subject_correction['original_subject'] == original
    assert corrected.subject_correction['subject'] == corrected.subject_raw
    assert all(cell.row_subject == corrected.subject_raw for cell in corrected.cells)
    assert before == [cell.model_dump(exclude={'row_subject'}) for row in fragment.rows for cell in row.cells]
    assert fragment.raw_table_html == table_html
    assert repair_subjects(report) == 0


@pytest.mark.parametrize('subject,rule_id', [
    ('分配股利、利润和偿付利息支付的现金', 'cash_flow.main.C34'),
    ('分配股利利润或偿付利息支付的现金', 'cash_flow.main.C34'),
    ('分配股利利润和偿付利息支付的现金', 'cash_flow.main.C34'),
    ('销售商品和提供劳务收到的现金', 'cash_flow.main.C5'),
    ('购买商品和接受劳务支付的现金', 'cash_flow.main.C9'),
    ('现金及现金等价物净增加/(减少)', 'cash_flow.main.C40'),
    ('现金及现金等价物净增加', 'cash_flow.main.C40'),
])
def test_standard_cash_connectors_and_punctuation_map_to_existing_targets(subject, rule_id):
    mapping = json.loads((ROOT / 'rules/cas_mapping.json').read_text(encoding='utf-8'))
    mapper = Mapper.__new__(Mapper)
    mapper.aliases = {normalize(key): normalize(value) for key, value in mapping['aliases'].items()}
    rule = next(rule for rule in mapping['rules'] if rule['id'] == rule_id)

    assert mapper.canonical(subject) in {
        mapper.canonical(name) for term in rule['terms'] for name in term['subjects']}


@pytest.mark.parametrize('kind,section', [
    (StatementKind.BALANCE_SHEET, '所有者权益'),
    (StatementKind.CASH_FLOW, '三、筹资活动产生的现金流量'),
])
@pytest.mark.parametrize('amount_cells', [('', ''), ('—', '-'), ('repeat', 'repeat')])
def test_continuation_header_boundary_preserves_first_empty_section(kind, section, amount_cells):
    values = [section if value == 'repeat' else value for value in amount_cells]
    matrix = [['项目', '本期金额', '上期金额'], [section, *values], ['实收资本', '100', '90']]

    assert _header_boundary(matrix, kind) == 1

    if amount_cells == ('repeat', 'repeat'):
        section_html = '<td colspan="3">' + section + '</td>'
    else:
        section_html = ''.join('<td>' + value + '</td>' for value in [section, *values])
    table_html = ('<table><tr><td>项目</td><td>本期金额</td><td>上期金额</td></tr><tr>'
                  + section_html + '</tr><tr><td>实收资本</td><td>100</td><td>90</td></tr></table>')
    fragment = parse_fragment(table_html, kind)

    assert fragment.rows[0].subject_raw == section
    assert fragment.rows[0].is_section
    assert fragment.rows[0].row_type == 'section'
    assert all(cell.value is None for cell in fragment.rows[0].cells)
    assert all(section not in row.raw_cells for row in fragment.structure_rows)
    assert [cell.value for cell in fragment.rows[1].cells] == [Decimal('100'), Decimal('90')]


@pytest.mark.parametrize('section', ['(一)按经营持续性分类', '(二)按所有权归属分类'])
@pytest.mark.parametrize('colspan', [True, False])
def test_only_physical_colspan_classification_rows_become_blank_sections(section, colspan):
    classification_cells = ('<td colspan="4">' + section + '</td>' if colspan else
                            ''.join('<td>' + section + '</td>' for _ in range(4)))
    table_html = ('<table><tr><td>项目</td><td>附注</td><td>2025年度</td><td>2024年度</td></tr>'
                  '<tr><td>四、净利润</td><td></td><td>100</td><td>90</td></tr><tr>'
                  + classification_cells + '</tr><tr><td>持续经营净利润</td><td></td>'
                  '<td>100</td><td>90</td></tr></table>')
    fragment = parse_fragment(table_html, StatementKind.INCOME_STATEMENT)
    classification = fragment.rows[1]

    assert classification.subject_raw == section
    assert classification.is_section is colspan
    assert classification.row_type == ('section' if colspan else 'account')
    assert [cell.missing_reason for cell in classification.cells] == [
        'blank' if colspan else 'unparseable'] * 2
    assert [cell.value for cell in classification.cells] == [None, None]
    assert [cell.raw_text for cell in classification.cells] == [section, section]
    assert [cell.value for cell in fragment.rows[2].cells] == [Decimal('100'), Decimal('90')]
    assert fragment.raw_table_html == table_html
