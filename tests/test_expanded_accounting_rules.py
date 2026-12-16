"""New presentation labels retain arithmetic, signs, and parent/child boundaries."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.reconciler import Cell, Equation, Graph, _Block, _Builder, evaluate, load_rules
from src.xls_adapter import Mapper


def make_block(kind, rows):
    graph = Graph()
    builder = _Builder(graph, load_rules())
    built = []
    for index, (raw, amount) in enumerate(rows):
        key = builder.subject(raw)
        cell_id = str(index)
        graph.cells[cell_id] = SimpleNamespace(
            id=cell_id, value=None if amount is None else Decimal(str(amount)),
            raw_text='' if amount is None else str(amount), unit_multiplier=Decimal(1),
            subject=key, source={}, original_value=None,
            metadata={'fragment_id': 'same-table', 'source_column_identifier': 'current'},
        )
        built.append({'row_id': 'row-' + cell_id, 'raw': raw, 'key': key,
                      'row_type': 'section' if amount is None else 'account',
                      'cells': {'current': cell_id}})
    block = _Block('standalone', kind, 'main', 'example', '2025', 'current', built,
                   {'current': {}}, 'example')
    return graph, builder, block


def apply(builder, block, *names):
    rules = {rule['id']: rule for rule in builder.c['rules']}
    for name in names:
        rule = rules[name]
        getattr(builder, rule['type'])(rule, block)


@pytest.mark.parametrize('subject', [
    '碳排放权资产', '合同履约成本', '合同取得成本', '合同结算',
    '非流动合同资产', '长期合同资产', '非流动合同负债', '长期合同负债',
    '长期租赁负债', '短期租赁负债', '一年内到期的租赁负债',
    '一年内到期的长期借款', '一年内到期的应付债券', '一年内到期的长期应付款',
    '一年内到期的长期应收款', '一年内到期的债权投资', '一年内到期的其他债权投资',
    '融出资金', '存出保证金', '存放同业款项', '贵金属', '应付短期融资款',
    '同业及其他金融机构存放款项', '应收代位追偿款', '独立账户资产', '独立账户负债',
    '保户储金及投资款', '应付赔付款', '应付保单红利',
    '消耗性生物资产', '开发产品', '开发成本', '待抵扣进项税额', '待认证进项税额',
    '增值税留抵税额', '预缴税费', '保户质押贷款', '一年内到期的长期应付职工薪酬',
    '一年内到期的持有至到期投资', '非流动合同履约成本', '非流动合同取得成本',
])
def test_registered_account_after_detail_run_remains_in_sum(subject):
    # The arithmetic engine follows the supplied section; export separately
    # establishes the actual asset/liability class and template destination.
    graph, builder, block = make_block('balance_sheet', [
        ('流动资产', None), ('其他应收款', 20), ('其中:应收利息', 5),
        (subject, 30), ('流动资产合计', 50),
    ])
    apply(builder, block, 'bs.current_assets_details')
    assert not graph.skipped
    assert evaluate(graph)[0]['status'] == 'balanced'
    assert subject in graph.equations[0].metadata['included_subjects']


@pytest.mark.parametrize('parent', ['存货', '无形资产', '开发支出'])
def test_data_resources_are_parent_details_not_extra_assets(parent):
    graph, builder, block = make_block('balance_sheet', [
        ('流动资产', None), (parent, 20), ('数据资源', 5),
        ('碳排放权资产', 30), ('流动资产合计', 50),
    ])
    apply(builder, block, 'bs.current_assets_details')
    assert not graph.skipped
    assert evaluate(graph)[0]['status'] == 'balanced'
    assert '数据资源' not in graph.equations[0].metadata['included_subjects']


@pytest.mark.parametrize('unknown', ['数据资源', '自定义新资产'])
def test_unknown_after_detail_run_still_blocks(unknown):
    graph, builder, block = make_block('balance_sheet', [
        ('流动资产', None), ('其他应收款', 20), ('其中:应收利息', 5),
        (unknown, 30), ('流动资产合计', 50),
    ])
    apply(builder, block, 'bs.current_assets_details')
    assert not graph.equations
    assert graph.skipped[0]['status'] == 'blocked'


@pytest.mark.parametrize('recovery,financial_recovery,cost_total', [
    (('减:摊回保险服务费用', 5), ('减:分出再保险财务收益', 3), 50),
    (('摊回保险服务费用', 5), ('分出再保险财务收益', 3), 50),
    (('摊回保险服务费用', -5), ('分出再保险财务收益', -3), 66),
    (('摊回保险服务费用(摊回以负号填列)', -5), ('分出再保险财务收益(收益以负号填列)', -3), 50),
])
@pytest.mark.parametrize('with_total', [False, True])
def test_insurance_cost_and_profit_share_signs_without_requiring_goods_cost(
        recovery, financial_recovery, cost_total, with_total):
    rows = [('营业总收入', 100), ('保险服务收入', 100)]
    if with_total:
        rows += [('营业总成本', cost_total)]
    rows += [('保险服务费用', 40), ('其中:当期赔款', 20), ('分出保费的分摊', 10),
             recovery, ('承保财务损失', 8), financial_recovery, ('营业利润', 100 - cost_total)]
    graph, builder, block = make_block('income_statement', rows)
    if with_total:
        apply(builder, block, 'income.cost_details')
    apply(builder, block, 'income.operating_profit')
    assert not graph.skipped
    assert all(result['status'] == 'balanced' for result in evaluate(graph))


@pytest.mark.parametrize(('printed_profit', 'expected_sign'), [(45, Decimal('1')), (55, Decimal('-1'))])
def test_export_loss_sign_uses_only_unique_exact_current_equation(monkeypatch, printed_profit, expected_sign):
    cells = {
        'profit': Cell('profit', Decimal(printed_profit), str(printed_profit), Decimal(1), '营业利润', {}),
        'revenue': Cell('revenue', Decimal(100), '100', Decimal(1), '营业收入', {}),
        'cost': Cell('cost', Decimal(50), '50', Decimal(1), '营业成本', {}),
        'loss': Cell('loss', Decimal(5), '5', Decimal(1), '资产减值损失', {}),
    }
    graph = Graph(cells=cells, equations=[Equation(
        'income', 'income.operating_profit', '营业利润',
        {'profit': Decimal(-1), 'revenue': Decimal(1), 'cost': Decimal(-1), 'loss': Decimal(-1)},
        'profit', metadata={'scope': 'standalone', 'kind': 'income_statement', 'period_role': 'current'})])
    monkeypatch.setattr('src.reconciler.build_graph', lambda *_args, **_kwargs: graph)
    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(report=object(), effective={})
    mapper.scope = 'standalone'
    sign = mapper._unique_income_loss_sign('loss')
    assert sign == expected_sign
    assert Decimal(100) - Decimal(50) - Decimal(5) * sign == printed_profit


def test_loss_sign_inference_stays_blocked_when_no_unique_exact_equation(monkeypatch):
    cells = {
        'profit': Cell('profit', Decimal(50), '50', Decimal(1), '营业利润', {}),
        'revenue': Cell('revenue', Decimal(100), '100', Decimal(1), '营业收入', {}),
        'cost': Cell('cost', Decimal(50), '50', Decimal(1), '营业成本', {}),
        'loss': Cell('loss', Decimal(5), '5', Decimal(1), '资产减值损失', {}),
    }
    equation = Equation('income', 'income.operating_profit', '营业利润',
        {'profit': Decimal(-1), 'revenue': Decimal(1), 'cost': Decimal(-1), 'loss': Decimal(-1)},
        'profit', metadata={'scope': 'standalone', 'kind': 'income_statement', 'period_role': 'current'})
    contradictory = Equation('conflict', 'income.other', '矛盾规则', dict(equation.coefficients),
        'profit', metadata={'scope': 'standalone', 'kind': 'income_statement', 'period_role': 'current'},
        constant=Decimal(10))
    graph = Graph(cells=cells, equations=[equation, contradictory])
    monkeypatch.setattr('src.reconciler.build_graph', lambda *_args, **_kwargs: graph)
    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(report=object(), effective={})
    mapper.scope = 'standalone'
    assert mapper._unique_income_loss_sign('loss') is None


def test_missing_every_core_cost_is_not_assumed_complete():
    _, builder, block = make_block('income_statement', [
        ('营业收入', 100), ('管理费用', 20), ('营业利润', 80),
    ])
    with pytest.raises(ValueError, match='核心收入或成本'):
        apply(builder, block, 'income.operating_profit')


@pytest.mark.parametrize('raw,amount,profit', [
    ('投资损失', 5, 45), ('减：投资收益', 5, 45), ('净敞口套期损失', 5, 45),
    ('汇兑损失', 5, 45), ('公允价值变动损失', 5, 45), ('资产处置损失', 5, 45),
    ('投资损失(损失以负号填列)', -5, 45),
    ('净敞口套期损失(损失以“－”号填列)', -5, 45),
    ('投资损失', -5, 55),
])
def test_independent_loss_labels_use_semantic_and_printed_signs(raw, amount, profit):
    graph, builder, block = make_block('income_statement', [
        ('营业收入', 100), ('营业成本', 50), (raw, amount), ('营业利润', profit),
    ])
    apply(builder, block, 'income.operating_profit')
    assert not graph.skipped
    assert evaluate(graph)[0]['status'] == 'balanced'


def test_finance_expense_fx_detail_is_not_a_second_loss_or_cost_boundary():
    graph, builder, block = make_block('income_statement', [
        ('营业总收入', 100), ('营业收入', 100), ('营业总成本', 60), ('营业成本', 50),
        ('财务费用', 10), ('其中:汇兑损失', 3), ('营业利润', 40),
    ])
    apply(builder, block, 'income.cost_details', 'income.operating_profit')
    assert not graph.skipped
    assert all(result['status'] == 'balanced' for result in evaluate(graph))


def test_loss_sign_conflict_is_not_resolved_by_guessing():
    _, builder, block = make_block('income_statement', [
        ('营业收入', 100), ('营业成本', 50), ('减:投资损失(损失以负号填列)', -5), ('营业利润', 45),
    ])
    with pytest.raises(ValueError, match='符号提示冲突'):
        apply(builder, block, 'income.operating_profit')


def test_unknown_income_item_still_blocks_instead_of_defaulting_to_other():
    graph, builder, block = make_block('income_statement', [
        ('营业收入', 100), ('营业成本', 50), ('未确认性质收益', 5), ('营业利润', 55),
    ])
    apply(builder, block, 'income.operating_profit')
    assert not graph.equations
    assert '未归入标准分类' in graph.skipped[0]['reason']


def test_slash_parenthetical_cash_change_label_has_a_reconciliation_alias():
    builder = _Builder(Graph(), load_rules())
    assert builder.subject('现金及现金等价物净增加/(减少)额') == 'cash_increase'
    assert builder.subject('现金及现金等价物净增加（减少）额') == 'cash_increase'


def test_cash_new_items_sum_only_in_their_sections_and_skip_explicit_details():
    graph, builder, block = make_block('cash_flow', [
        ('经营活动产生的现金流量', None), ('收到的税费返还', 20), ('其中:收到增值税留抵退税款', 8),
        ('收到的其他与经营活动有关的现金', 10), ('经营活动现金流入小计', 30),
        ('缴回增值税留抵退税款', 4), ('支付的其他与经营活动有关的现金', 6), ('经营活动现金流出小计', 10),
        ('筹资活动产生的现金流量', None), ('取得借款收到的现金', 100), ('筹资活动现金流入小计', 100),
        ('偿还租赁负债本金和利息支付的现金', 12), ('其中:租赁负债利息', 2),
        ('支付的其他与筹资活动有关的现金', 5), ('筹资活动现金流出小计', 17),
    ])
    apply(builder, block, 'cash.operating_inflow_details', 'cash.operating_outflow_details',
          'cash.financing_inflow_details', 'cash.financing_outflow_details')
    assert not graph.skipped
    assert all(result['status'] == 'balanced' for result in evaluate(graph))


def test_equity_and_cash_name_variants_share_canonical_subjects():
    builder = _Builder(Graph(), load_rules())
    for left, right in [
        ('所有者投入和减少资本', '股东投入和减少资本'),
        ('股份支付计入所有者权益的金额', '股份支付计入股东权益的金额'),
        ('所有者权益内部结转', '股东权益内部结转'),
        ('支付其他与投资活动有关的现金', '支付的其他与投资活动有关的现金'),
    ]:
        assert builder.subject(left) == builder.subject(right)


@pytest.mark.parametrize('left,right', [
    ('应收账款', '合同资产'), ('固定资产', '在建工程'), ('在建工程', '工程物资'),
    ('长期应付款', '专项应付款'), ('应收利息', '应收股利'), ('应付利息', '应付股利'),
    ('存货', '合同资产'), ('长期应付款', '租赁负债'), ('使用权资产', '其他非流动资产'),
])
@pytest.mark.parametrize('join', ['及', '和'])
def test_combined_total_and_adjacent_components_are_not_counted_twice(left, right, join):
    graph, builder, block = make_block('balance_sheet', [
        ('流动资产', None), ('货币资金', 10), (left + join + right, 30),
        (left, 20), (right, 10), ('流动资产合计', 40),
    ])
    apply(builder, block, 'bs.current_assets_details')
    assert not graph.skipped
    assert evaluate(graph)[0]['status'] == 'balanced'
    assert graph.equations[0].metadata['included_subjects'] == ['货币资金', left + join + right]


def test_combined_total_does_not_claim_unrelated_fragment_as_its_detail():
    graph, builder, block = make_block('balance_sheet', [
        ('固定资产及在建工程', 30), ('固定资产', 20), ('在建工程', 10),
    ])
    graph.cells['1'].metadata['fragment_id'] = 'other-table'
    structure = builder._structure({'tree': 'balance_sheet'}, block.rows)
    assert 'row-1' not in structure['subitems']


def test_unknown_child_after_combined_total_still_needs_classification():
    graph, builder, block = make_block('balance_sheet', [
        ('流动资产', None), ('应收账款及合同资产', 30), ('应收账款', 20),
        ('未知项目', 10), ('流动资产合计', 40),
    ])
    apply(builder, block, 'bs.current_assets_details')
    assert not graph.equations and graph.skipped[0]['status'] == 'blocked'


def test_duplicate_formula_subject_selects_only_source_populated_occurrence():
    graph, builder, block = make_block('balance_sheet', [
        ('资产总计', None), ('资产总计', 100)])
    block.rows[0]['row_type'] = 'account'
    assert builder.row(block, 'assets_total')['row_id'] == 'row-1'

    graph, builder, block = make_block('balance_sheet', [
        ('资产总计', 100), ('资产总计', 100)])
    with pytest.raises(ValueError, match='科目名称重复'):
        builder.row(block, 'assets_total')


@pytest.mark.parametrize('usage', ['5', '-5'])
def test_equity_matrix_hierarchy_reconciles_category_and_reserve_use_sign(usage):
    graph, builder, block = make_block('equity_changes', [
        ('三、本年增减变动金额', 5),
        ('（一）综合收益总额', 10), ('1.净利润', 10),
        ('（二）专项储备', -5), ('1.本期使用专项储备', usage),
        ('四、本年年末余额', 5),
    ])
    apply(builder, block, 'equity.change_details')
    assert not graph.skipped
    assert len(graph.equations) == 3
    assert all(result['status'] == 'balanced' for result in evaluate(graph))


def test_equity_matrix_hierarchy_blocks_unclassified_numbered_siblings():
    graph, builder, block = make_block('equity_changes', [
        ('三、本年增减变动金额', 15),
        ('（一）综合收益总额', 10), ('1.净利润', 10), ('新出现的未分类项目', 5),
        ('（二）所有者投入和减少资本', 5), ('1.投入资本', 5),
        ('四、本年年末余额', 15),
    ])
    apply(builder, block, 'equity.change_details')
    assert not graph.equations
    assert graph.skipped[0]['status'] == 'blocked'
    assert '新出现的未分类项目' in graph.skipped[0]['reason']


def test_matrix_hierarchy_ignores_source_empty_separator_rows():
    graph, builder, block = make_block('equity_changes', [
        ('三、本年增减变动金额', 15), ('', None),
        ('（一）综合收益总额', 10), ('1.净利润', 10),
        ('（二）所有者投入和减少资本', 5), ('1.投入资本', 5),
        ('四、本年年末余额', 15)])
    block.rows[1]['row_type'] = 'account'
    rule = next(rule for rule in builder.c['rules'] if rule['id'] == 'equity.change_details')
    builder.matrix_hierarchy(rule, block)
    assert not graph.skipped
    assert len(graph.equations) == 3
    assert all(result['status'] == 'balanced' for result in evaluate(graph))


def _section_sum_with_unconfirmed(total, known, continuations):
    rows = [('营业总收入', total), ('营业收入', known)]
    rows.extend((label, amount) for label, amount in continuations)
    rows.append(('营业成本', 0))
    graph, builder, block = make_block('income_statement', rows)
    ambiguous = [row for row in block.rows if row['raw'].startswith('待分类续行')]
    builder._structure = lambda rule, span: {
        'unconfirmed': ambiguous, 'nets': [], 'subitems': set(), 'subtotal_children': set()}
    rule = {'id': 'test.section_sum', 'description': '合计明细', 'start': 'revenue_total',
            'end': 'cost', 'target': 'revenue_total', 'tree': 'income_statement'}
    builder.section_sum(rule, block)
    return graph


def test_section_sum_proves_whereof_continuation_is_subitem_by_exact_total():
    graph = _section_sum_with_unconfirmed(100, 100, [('待分类续行：说明', 20)])
    assert not graph.skipped
    equation = graph.equations[0]
    assert '待分类续行：说明' not in equation.metadata['included_subjects']
    assert evaluate(graph)[0]['status'] == 'balanced'
    assert equation.metadata['arithmetic_hierarchy_resolution']['decision'] == 'exclude_as_subitems'


def test_section_sum_does_not_infer_unknown_account_from_inclusive_balance():
    graph = _section_sum_with_unconfirmed(100, 80, [('待分类续行：说明', 20)])
    assert not graph.equations
    assert graph.skipped[0]['status'] == 'blocked'


def test_section_sum_keeps_nonunique_hierarchy_arithmetic_blocked():
    graph = _section_sum_with_unconfirmed(100, 100,
        [('待分类续行：正数', 10), ('待分类续行：负数', -10)])
    assert not graph.equations
    assert graph.skipped[0]['status'] == 'blocked'


def test_section_sum_keeps_zero_unconfirmed_subitems_explicit():
    graph = _section_sum_with_unconfirmed(100, 100, [('待分类续行：零值', 0)])
    assert not graph.skipped
    assert graph.equations[0].metadata['unconfirmed_zero_subitems'] == ['待分类续行：零值']


def test_first_whereof_belongs_to_subtotal_but_nested_whereof_is_excluded():
    graph, builder, block = make_block('income_statement', [
        ('一、营业总收入', 100), ('其中:营业收入', 100), ('其中:商品销售收入', 80),
        ('△利息收入', 0), ('△已赚保费', 0), ('△手续费及佣金收入', 0),
        ('二、营业总成本', 70), ('其中:营业成本', 50), ('其中:直接材料', 20),
        ('△利息支出', 0), ('税金及附加', 5), ('其中:城市维护建设税', 2),
        ('销售费用', 5), ('管理费用', 8), ('研发费用', 3), ('财务费用', -1),
        ('其中:利息费用', 0), ('利息收入', 1), ('汇兑净损失', 0), ('其他', 0),
        ('加:其他收益', 2), ('营业利润', 32),
    ])
    apply(builder, block, 'income.revenue_details', 'income.cost_details', 'income.operating_profit')
    assert not graph.skipped
    assert all(result['status'] == 'balanced' for result in evaluate(graph))
    revenue, cost = graph.equations[:2]
    assert '其中:营业收入' in revenue.metadata['included_subjects']
    assert '其中:商品销售收入' not in revenue.metadata['included_subjects']
    assert '其中:营业成本' in cost.metadata['included_subjects']
    assert '其中:直接材料' not in cost.metadata['included_subjects']
    assert '其中:城市维护建设税' not in cost.metadata['included_subjects']
