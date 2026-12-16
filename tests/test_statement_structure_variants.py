"""Presentation variants must not invent, discard or change source amounts."""
from decimal import Decimal
from html import escape
from types import SimpleNamespace

import pytest

from src.logical_tables import assemble_logical_tables
from src.md_parser import Block, _parse_table
from src.reconciler import Graph, _Block, _Builder, build_graph, evaluate, load_rules
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.table_structure import (cash_change_terminal_observed, empty_section_heading,
                                 equity_milestone_subject, subtable_heading, terminal_observed)
from src.xls_adapter import _rows


def fragment(kind, rows):
    html = '<table><tr><td>项目</td><td>本期金额</td><td>上期金额</td></tr>'
    for label, current, prior in rows:
        html += '<tr>' + ''.join('<td>' + escape(value) + '</td>' for value in (label, current, prior)) + '</tr>'
    return _parse_table(Block('', SourceLocation(), html + '</table>'), kind,
                        Scope.STANDALONE, '示例报表', AmountUnit.YUAN, '元', 1)


@pytest.mark.parametrize('kind,heading', [
    (StatementKind.CASH_FLOW, '经营活动产生的现金流量'),
    (StatementKind.CASH_FLOW, '投资活动产生的现金流量'),
    (StatementKind.CASH_FLOW, '筹资活动产生的现金流量'),
    (StatementKind.BALANCE_SHEET, '流动资产'),
    (StatementKind.BALANCE_SHEET, '非流动负债'),
])
@pytest.mark.parametrize('suffix', [':12345678', '：９８７６５', ': 12 34', ':', ''])
def test_empty_known_sections_normalize_numeric_suffix_and_keep_raw(kind, heading, suffix):
    raw = '一、' + heading + suffix
    table = fragment(kind, [(raw, '', '—'), ('货币资金', '12', '10')])
    row = table.rows[0]
    assert row.subject_raw == raw
    assert raw in table.raw_table_html
    assert row.subject_normalized == heading
    assert row.row_type == 'section' and row.is_section
    assert [c.raw_text for c in row.cells] == ['', '—']
    assert all(c.value is None and c.row_subject == heading for c in row.cells)
    if suffix and any(c.isdigit() for c in suffix):
        assert any('数字噪声' in warning for warning in table.extraction_warnings)


@pytest.mark.parametrize(('kind', 'heading', 'expected'), [
    (StatementKind.BALANCE_SHEET, '所有者权益', '所有者权益'),
    (StatementKind.BALANCE_SHEET, '股东权益', '股东权益'),
    (StatementKind.CASH_FLOW, '经营活动产生/(使用)的现金流量', '经营活动产生的现金流量'),
    (StatementKind.CASH_FLOW, '投资活动使用/(产生)的现金流量', '投资活动使用的现金流量'),
    (StatementKind.CASH_FLOW_SUPPLEMENT, '调整', '调整'),
])
def test_empty_known_sections_include_equity_cash_direction_and_supplement_labels(kind, heading, expected):
    raw = heading + '：123456'
    table = fragment(kind, [(raw, '', '—'), ('项目明细', '12', '10')])
    row = table.rows[0]
    assert row.subject_raw == raw
    assert row.subject_normalized == expected
    assert row.row_type == 'section'
    assert all(cell.value is None and cell.missing_reason in ('blank', 'dash') for cell in row.cells)


def test_empty_section_heading_recognizes_standalone_supplement_adjustment_caption():
    assert empty_section_heading('cash_flow_supplement', '调整') == '调整'
    assert empty_section_heading('cash_flow', '经营活动产生/(使用)的现金流量') == '经营活动产生/(使用)的现金流量'


@pytest.mark.parametrize('amount', ['0', '12.34', '-3', '无法辨认'])
def test_heading_cleanup_never_hides_disclosed_or_unparseable_amount(amount):
    raw = '经营活动产生的现金流量:123456'
    table = fragment(StatementKind.CASH_FLOW, [(raw, '', amount), ('期末现金及现金等价物余额', '10', '8')])
    row = table.rows[0]
    assert row.row_type == 'account'
    assert row.subject_normalized == raw
    assert row.cells[1].raw_text == amount
    assert not any('数字噪声' in warning for warning in table.extraction_warnings)


def test_cash_statement_terminal_and_supplement_subtables_accept_year_end_and_lettered_titles():
    assert terminal_observed('cash_flow', ['年末现金及现金等价物余额'])
    assert terminal_observed('cash_flow', ['现金及现金等价物年末余额'])
    assert subtable_heading('(b) 现金净变动情况') == 'cash_change'
    assert subtable_heading('（b）现金的净增加额') == 'cash_change'
    assert cash_change_terminal_observed(['现金的净增加额'])
    assert cash_change_terminal_observed(['现金净变动情况'])
    assert subtable_heading('(c) 现金') == 'cash_composition'


@pytest.mark.parametrize('label', [
    '经营活动产生的现金流量净额:123456',
    '经营活动产生的现金流量:1.25',
    '经营活动产生的现金流量:-1234',
    '经营活动产生的现金流量:调整后',
    '其他项目:123456',
])
def test_cleanup_does_not_generalize_to_totals_accounts_or_arbitrary_suffixes(label):
    table = fragment(StatementKind.CASH_FLOW, [('一、经营活动产生的现金流量:', '', ''),
        (label, '', ''), ('期末现金及现金等价物余额', '10', '8')])
    assert table.rows[1].subject_normalized == label
    assert table.rows[1].row_type == 'account'


def test_cleaned_heading_is_shared_by_reconciliation_and_mapping_context(monkeypatch):
    table = fragment(StatementKind.CASH_FLOW, [
        ('一、经营活动产生的现金流量:987654321', '', ''),
        ('销售商品、提供劳务收到的现金', '120', '100'),
        ('收到的税费返还', '', ''),
        ('收到其他与经营活动有关的现金', '10', '5'),
        ('经营活动现金流入小计', '130', '105'),
        ('购买商品、接受劳务支付的现金', '30', '20'),
        ('支付给职工及为职工支付的现金', '50', '40'),
        ('支付的各项税费', '5', '5'),
        ('支付其他与经营活动有关的现金', '15', '10'),
        ('经营活动现金流出小计', '100', '75'),
        ('经营活动产生的现金流量净额', '30', '30'),
    ])
    report = FinancialReport(markdown_file='synthetic', statements=[table])
    assemble_logical_tables(report)
    config = load_rules()
    config['rules'] = [rule for rule in config['rules'] if rule['id'] in (
        'cash.operating_inflow_details', 'cash.operating_outflow_details', 'cash.operating_net')]
    monkeypatch.setattr('src.reconciler.load_rules', lambda _: config)
    graph = build_graph(report)
    assert not graph.skipped
    assert len(graph.equations) == 3
    assert all(result['status'] == 'balanced' for result in evaluate(graph))
    current = next(b for b in report.logical_statements[0].period_blocks if b.period_role == 'current')
    rows = _rows(current, 'cash_flow')
    assert rows[1]['context'] == 'operating'
    assert rows[1]['row'].subject_raw == '销售商品、提供劳务收到的现金'


@pytest.mark.parametrize(('raw', 'normalized'), [
    ('2023年1月1日余额附注', '本年年初余额'),
    ('营业收入', '本年年初余额'),
    ('2023年1月1日余额', '货币资金'),
    ('2023年12月31日余额', '利润总额'),
])
def test_equity_milestone_mapping_requires_exact_date_and_supported_standard(raw, normalized):
    assert equity_milestone_subject(raw, normalized) == raw


def test_vertical_equity_dates_keep_raw_while_reconciling_and_mapping_milestones(monkeypatch):
    html = ('<table><tr><td>项目</td><td>实收资本</td></tr>'
            '<tr><td>2022年1月1日余额</td><td>8</td></tr>'
            '<tr><td>2022年度增减变动金额</td><td>2</td></tr>'
            '<tr><td>2022年12月31日余额</td><td>10</td></tr>'
            '<tr><td>加：会计政策变更</td><td>2</td></tr>'
            '<tr><td>2023年1月1日余额</td><td>12</td></tr>'
            '<tr><td>2023年度增减变动金额</td><td>3</td></tr>'
            '<tr><td>2023年12月31日余额</td><td>15</td></tr></table>')
    table = _parse_table(Block('', SourceLocation(), html), StatementKind.EQUITY_CHANGES,
        Scope.STANDALONE, '所有者权益变动表', AmountUnit.YUAN, '元', 1)
    report = FinancialReport(markdown_file='synthetic', statements=[table])
    assemble_logical_tables(report)
    config = load_rules()
    config['rules'] = [rule for rule in config['rules'] if rule['id'] in ('equity.opening', 'equity.ending')]
    monkeypatch.setattr('src.reconciler.load_rules', lambda _: config)
    graph = build_graph(report)
    assert not graph.skipped
    assert len(graph.equations) == 2
    assert all(result['status'] == 'balanced' for result in evaluate(graph))
    assert '2023年1月1日余额' in {cell.subject for cell in graph.cells.values()}
    current = next(block for block in report.logical_statements[0].period_blocks
                   if block.period_role == 'current')
    rows = _rows(current, 'equity_changes')
    assert [row['subject'] for row in rows] == [
        '上年年末余额', '会计政策变更', '本年年初余额', '本年增减变动金额', '本年年末余额']
    assert [row['row'].subject_raw for row in rows] == [
        '2022年12月31日余额', '加：会计政策变更', '2023年1月1日余额',
        '2023年度增减变动金额', '2023年12月31日余额']


def income(rows):
    graph = Graph()
    builder = _Builder(graph, load_rules())
    built = []
    for index, (raw, amount) in enumerate(rows):
        cell_id = str(index)
        graph.cells[cell_id] = SimpleNamespace(id=cell_id, value=Decimal(str(amount)),
            raw_text=str(amount), unit_multiplier=Decimal(1), metadata={}, source={})
        built.append({'row_id': cell_id, 'raw': raw, 'key': builder.subject(raw),
                      'row_type': 'account', 'cells': {'current': cell_id}})
    block = _Block('standalone', 'income_statement', 'main', 'example', '2025', 'current',
                   built, {'current': {}}, 'example')
    rules = {r['id']: r for r in builder.c['rules']}
    return graph, builder, block, rules


@pytest.mark.parametrize('cost_label', ['营业成本', '其中:营业成本', '利息支出', '保险服务费用', '手续费及佣金支出'])
def test_standalone_revenue_total_does_not_require_unprinted_cost_subtotal(cost_label):
    graph, builder, block, rules = income([
        ('营业总收入', 200), (cost_label, 140), ('税金及附加', 10), ('营业利润', 50)])
    builder.section_sum(rules['income.revenue_details'], block)
    builder.linear(rules['income.operating_profit'], block)
    assert graph.skipped[0]['status'] == 'not_applicable'
    assert len(graph.equations) == 1
    assert evaluate(graph)[0]['status'] == 'balanced'
    graph.cells['3'].value = Decimal(51)
    assert evaluate(graph)[0]['status'] == 'unbalanced'


@pytest.mark.parametrize('with_cost_total', [False, True])
@pytest.mark.parametrize('wrong_revenue_component', [False, True])
def test_disclosed_revenue_details_still_reconcile_with_or_without_cost_subtotal(with_cost_total, wrong_revenue_component):
    rows = [('营业总收入', 200), ('其中:营业收入', 160 if not wrong_revenue_component else 161), ('利息收入', 40)]
    if with_cost_total:
        rows.append(('营业总成本', 150))
    rows += [('营业成本', 130), ('财务费用', 20), ('其中:利息收入', 2), ('营业利润', 50)]
    graph, builder, block, rules = income(rows)
    builder.section_sum(rules['income.revenue_details'], block)
    assert not graph.skipped and len(graph.equations) == 1
    result = evaluate(graph)[0]
    assert result['status'] == ('unbalanced' if wrong_revenue_component else 'balanced')
    assert graph.equations[0].metadata['included_subjects'] == ['其中:营业收入', '利息收入']


def test_missing_end_boundary_is_still_blocking_not_optional():
    _, builder, block, rules = income([('营业总收入', 200), ('营业收入', 200)])
    with pytest.raises(ValueError, match='结束边界'):
        builder.section_sum(rules['income.revenue_details'], block)


def test_nonempty_unknown_detail_span_is_not_skipped_as_standalone_total():
    graph, builder, block, rules = income([
        ('营业总收入', 200), ('其中:无法确认的项目', 200), ('营业成本', 150), ('营业利润', 50)])
    with pytest.raises(ValueError, match='不能证明加总'):
        builder.section_sum(rules['income.revenue_details'], block)
    assert not graph.skipped and not graph.equations
