from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.logical_tables import assemble_logical_tables
from src.md_parser import Block, _parse_table
from src.periods import periods_match
from src.reconciler import Cell, Graph, _Block, _Builder, evaluate, load_rules
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.supplement_filter import cash_detail_heading, filter_cash_composition_rows
from src.table_structure import subtable_heading, terminal_observed
from src.xls_adapter import _cell_id
from test_expanded_accounting_rules import apply, make_block
from test_expanded_template_mapping import finish, make_mapper, mapped
from test_supplement_exclusion import CASH_CHANGE, INDIRECT, assemble, block, table


def _reconciled_mapper(values, kind, subtype, rule_id):
    mapper = make_mapper(values, kind, subtype)
    config = load_rules()
    config['rules'] = [rule for rule in config['rules'] if rule['id'] == rule_id]
    graph = Graph()
    builder = _Builder(graph, config)
    rows = []
    for item in mapper.rows[(kind, subtype)]:
        label = item['row'].subject_raw
        ref = item['row'].cells['current']
        identity = _cell_id(ref)
        value = mapper.value(ref)
        graph.cells[identity] = Cell(identity, value, str(value), Decimal(1), label, {})
        rows.append({'key': builder.subject(label), 'raw': label, 'row_type': 'account',
                     'row_id': identity, 'cells': {'current': identity}})
    builder.blocks = [_Block('standalone', kind, subtype, kind, '2025', 'current', rows, {}, kind)]
    builder.apply()
    assert not graph.skipped
    assert len(graph.equations) == 1 and evaluate(graph)[0]['status'] == 'balanced'
    mapper.bundle = SimpleNamespace(report=FinancialReport(markdown_file='synthetic'), effective={})
    mapper._sign_inference_graph = graph
    return finish(mapper)


def test_loss_caption_and_two_negative_impairments_follow_reconciled_operating_profit():
    mapper = _reconciled_mapper([
        ('营业收入', 100), ('营业成本', 80), ('信用减值损失', '-12.25'),
        ('资产减值损失', '-33.50'), ('营业亏损', '-25.75'), ('亏损总额', '-25.75'),
        ('净亏损', '-25.75')], 'income_statement', 'main', 'income.operating_profit')
    impairment = mapped(mapper, 'C10', '利润表')
    assert impairment['value'] == '45.75'
    assert [part['coefficient'] for part in impairment['sources']] == ['-1', '-1']
    for address in ('C16', 'C20', 'C23'):
        entry = mapped(mapper, address, '利润表')
        assert entry['check_only'] and entry['value'] == '-25.75'
    assert not [issue for issue in mapper.diagnostics if issue['severity'] == 'blocking']
    indirect = finish(make_mapper([('净亏损', '-25.75')], 'cash_flow_supplement', 'indirect_reconciliation'))
    assert mapped(indirect, 'C44', '现金流量表')['value'] == '-25.75'


@pytest.mark.parametrize('suffix', ['综合收益', '综合亏损', '综合亏损总额', '综合收益总额'])
def test_comprehensive_attribution_aliases_have_reference_and_terminal_evidence(suffix):
    parent = '归属于母公司所有者的' + suffix
    minority = '归属于少数股东的' + suffix
    builder = _Builder(Graph(), load_rules())
    assert builder.subject(parent) == 'comprehensive_income_parent'
    assert builder.subject(minority) == 'comprehensive_income_minority'
    assert terminal_observed('income_statement', [parent])
    assert terminal_observed('income_statement', [parent, minority])
    assert not terminal_observed('income_statement', [minority, '其中：其他'])
    mapper = finish(make_mapper([('综合亏损总额', -100), (parent, -80), (minority, -20)], 'income_statement'))
    assert not any(issue['code'] == 'UNMAPPED_AMOUNT' for issue in mapper.diagnostics)
    assert any(issue['code'] == 'VERIFIED_TOTAL_REFERENCE' and issue['reference_checks']
               for issue in mapper.diagnostics)


@pytest.mark.parametrize('owner', ['母公司所有者', '母公司股东'])
def test_parent_net_loss_is_a_recognized_profit_attribution(owner):
    label = f'归属于{owner}的净亏损'
    assert _Builder(Graph(), load_rules()).subject(label) == 'net_profit_parent'
    assert terminal_observed('income_statement', [label])
    assert terminal_observed('income_statement', ['归属于少数股东的净亏损'])
    mapper = make_mapper([], 'income_statement')
    assert mapper.canonical(label) == mapper.canonical('归属于母公司所有者的净利润')


@pytest.mark.parametrize('previous', [True, False])
def test_single_year_equity_milestones_preserve_source_and_opening_evidence(previous):
    labels = ['2027年1月1日余额', '2027年度增减变动金额', '2027年12月31日余额']
    values = [100, 20, 120]
    expected = ['本年年初余额', '本年增减变动金额', '本年年末余额']
    if previous:
        labels.insert(0, '2026年12月31日余额')
        values.insert(0, 100)
        expected.insert(0, '上年年末余额')
    html = '<table><tr><td>项目</td><td>实收资本</td></tr>' + ''.join(
        f'<tr><td>{label}</td><td>{amount}</td></tr>' for label, amount in zip(labels, values)) + '</table>'
    fragment = _parse_table(Block('', SourceLocation(original_pdf_page_no=7), html),
                            StatementKind.EQUITY_CHANGES, Scope.STANDALONE,
                            '所有者权益变动表', AmountUnit.YUAN, '元', 1)
    assert [row.subject_raw for row in fragment.rows] == labels
    assert [row.subject_normalized for row in fragment.rows] == expected
    assert [row.cells[0].value for row in fragment.rows] == values
    assert {column.period for column in fragment.columns} == {'2027'}
    assert terminal_observed('equity_changes', labels)
    assert terminal_observed('equity_changes', ['2027年12月31日'])
    assert not terminal_observed('equity_changes', ['2027年1月1日余额'])
    graph, builder, equity = make_block('equity_changes', list(zip(expected, values)))
    apply(builder, equity, 'equity.opening', 'equity.ending')
    assert [item['status'] for item in graph.skipped] == ([] if previous else ['not_applicable'])
    assert len(graph.equations) == (2 if previous else 1)
    assert all(result['status'] == 'balanced' for result in evaluate(graph))


@pytest.mark.parametrize('adjustment', ['会计政策变更', '前期差错更正'])
def test_equity_opening_requires_prior_year_when_an_adjustment_is_present(adjustment):
    graph, builder, equity = make_block('equity_changes', [(adjustment, 10), ('本年年初余额', 110)])
    with pytest.raises(ValueError, match='上年年末余额'):
        apply(builder, equity, 'equity.opening')
    assert not graph.equations and not graph.skipped


@pytest.mark.parametrize('category,child', [
    ('所有者投入和减少资本', '所有者投入资本'), ('所有者投入和减少资本', '所有者投入的普通股'),
    ('所有者投入和减少资本', '其他权益工具持有者投入资本'),
    ('所有者投入和减少资本', '股份支付计入所有者权益的金额'), ('利润分配', '提取盈余公积'),
    ('所有者权益内部结转', '盈余公积弥补亏损'), ('专项储备', '本期提取'),
])
def test_known_unnumbered_equity_children_aggregate_once_within_their_category(category, child):
    graph, builder, equity = make_block('equity_changes', [
        ('本年年初余额', 100), ('本年增减变动金额', 20), (f'（二）{category}', 20),
        (child, 20), ('本年年末余额', 120)])
    apply(builder, equity, 'equity.change_details', 'equity.ending')
    assert not graph.skipped and len(graph.equations) == 3
    assert graph.equations[1].metadata['included_subjects'] == [child]
    assert all(result['status'] == 'balanced' for result in evaluate(graph))
    graph, builder, equity = make_block('equity_changes', [
        ('本年年初余额', 100), ('本年增减变动金额', None), (f'（二）{category}', 20),
        (child, 20), ('本年年末余额', 120)])
    apply(builder, equity, 'equity.ending')
    assert evaluate(graph)[0]['status'] == 'balanced'


@pytest.mark.parametrize('child', ['无法确认性质的子项', '提取盈余公积'])
def test_unrecognized_or_misplaced_unnumbered_equity_child_is_blocking(child):
    graph, builder, equity = make_block('equity_changes', [
        ('本年增减变动金额', 20), ('（二）所有者投入和减少资本', 20), (child, 20), ('本年年末余额', 120)])
    apply(builder, equity, 'equity.change_details')
    assert not graph.equations and graph.skipped[0]['status'] == 'blocked'
    assert child in graph.skipped[0]['reason']


@pytest.mark.parametrize('caption', ['(c) 支付的其他与筹资活动有关的现金', '收到其他与经营活动有关的现金',
                                     '（d）收到的其他与投资活动有关的现金'])
def test_cash_detail_caption_excludes_note_table_and_retains_source(caption):
    assert cash_detail_heading(caption)
    assert not cash_detail_heading('经营活动产生的现金流量净额')
    assert subtable_heading('(a) 将净亏损调节为经营活动现金流量') == 'indirect_reconciliation'
    detail = table(['融资手续费', '其他明细'])
    report = assemble([block(table(INDIRECT), 1), Block(caption, SourceLocation(original_pdf_page_no=2)),
                       block(detail, 2), block(table(CASH_CHANGE), 3)])
    assert any(item.raw_table_html == detail for item in report.excluded_tables)
    assert [row.subject_raw for fragment in report.statements for row in fragment.rows] == INDIRECT + CASH_CHANGE


@pytest.mark.parametrize('heading', ['(e) 现金及现金等价物', '（f）现金', None])
def test_restricted_funds_composition_is_excluded_until_a_retained_subtable(heading):
    composition = ['货币资金', '减：受到限制的银行存款', '现金及现金等价物年末余额']
    if heading:
        assert subtable_heading(heading) == 'cash_composition'
        composition.insert(0, heading)
    selected = filter_cash_composition_rows([[label] for label in composition + CASH_CHANGE])
    assert selected.excluded_indices == tuple(range(len(composition)))
    assert selected.first_subtype == 'cash_change'
    html = table(composition)
    report = assemble([block(table(INDIRECT), 1), block(html, 2), block(table(CASH_CHANGE), 3)])
    assert any(item.raw_table_html == html for item in report.excluded_tables)
    assert [row.subject_raw for fragment in report.statements for row in fragment.rows] == INDIRECT + CASH_CHANGE


@pytest.mark.parametrize('endpoint,compatible', [('2025-12-31', True), ('2025-09-30', False), ('2024-12-31', False)])
def test_supplement_continuations_only_accept_matching_period_endpoints(endpoint, compatible):
    fragments = []
    for index, (labels, period) in enumerate([(INDIRECT, '2025'), (CASH_CHANGE, endpoint)], 1):
        fragment = _parse_table(block(table(labels), index), StatementKind.CASH_FLOW_SUPPLEMENT,
                                Scope.STANDALONE, '现金流量表补充资料', AmountUnit.YUAN, '元', index)
        fragment.columns[0].period = period
        fragments.append(fragment)
    fragments[1].continuation_of = fragments[0].statement_id
    report = FinancialReport(markdown_file='synthetic', statements=fragments)
    assemble_logical_tables(report)
    assert periods_match('2025年度', endpoint, allow_endpoint=True) is compatible
    assert not periods_match('2025年度', endpoint)
    conflicts = [item for item in report.structural_diagnostics if item.code == 'PERIOD_CONFLICT']
    assert bool(conflicts) is not compatible


@pytest.mark.parametrize('end,opening', [
    ('现金及现金等价物的年末余额', '减：现金及现金等价物的年初余额'),
    ('现金及现金等价物的期末余额', '减：现金及现金等价物的期初余额'),
    ('现金的年末余额', '减：现金的年初余额'),
])
def test_combined_cash_balances_reconcile_negative_opening_and_export_positive_deduction(end, opening):
    mapper = _reconciled_mapper([(end, 160), (opening, -100), ('现金及现金等价物净增加额', 60)],
                                'cash_flow_supplement', 'cash_change', 'supplement.cash_change')
    assert mapped(mapper, 'C71', '现金流量表')['value'] == '160.00'
    assert mapped(mapper, 'C72', '现金流量表')['value'] == '100.00'
    assert mapped(mapper, 'C76', '现金流量表')['value'] == '60.00'
    assert mapped(mapper, 'C72', '现金流量表')['sources'][0]['effective_value_yuan'] == '-100'
    assert not any(issue['severity'] == 'blocking' for issue in mapper.diagnostics)
