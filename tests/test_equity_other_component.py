from decimal import Decimal

import pytest

from src.reconciler import Cell, Graph, _Block, _Builder, evaluate, load_rules


def test_standalone_other_equity_is_counted_separately_from_other_equity_tools():
    config = load_rules()
    wanted = {'equity.horizontal_parent', 'equity.horizontal_total', 'equity.subtotal_total'}
    config['rules'] = [r for r in config['rules'] if r['id'] in wanted]
    graph, columns, cells = Graph(), {}, {}
    labels = [('实收资本', '100'), ('其他权益工具 / 优先股', '5'), ('其他权益工具 / 其他', '7'),
              ('未分配利润', '20'), ('其他', '3'), ('小计', '135'),
              ('少数股东权益', '10'), ('所有者权益合计', '145')]
    for index, (label, value) in enumerate(labels):
        col = f'c{index}'
        columns[col] = {'label': '2025年1-9月 / 归属于母公司所有者权益 / ' + label}
        graph.cells[col] = Cell(col, Decimal(value), value, Decimal(1), '本年年末余额', {})
        cells[col] = col
    block = _Block('consolidated', 'equity_changes', 'main', 'current', '2025-01-01/2025-09-30',
                   'current', [{'key': 'year_ending', 'raw': '四、本年年末余额', 'row_type': 'account',
                                'row_id': 'end', 'cells': cells}], columns, 'equity')
    engine = _Builder(graph, config)
    engine.blocks = [block]
    assert engine._component(block, 'c2') == 'other_equity_tools'
    assert engine._component(block, 'c4') == 'other_equity'
    engine.apply()
    assert not graph.skipped
    assert len(graph.equations) == 3
    assert all(result['status'] == 'balanced' for result in evaluate(graph))


def test_cash_composition_and_variation_wording_are_distinct_but_equivalent():
    engine = _Builder(Graph(), load_rules())
    assert engine.subject('三、年末现金和现金等价物余额') == 'cash_ending'
    assert engine.subject('期末现金和现金等价物余额') == 'cash_ending'
    assert engine.subject('现金等价物') == 'cash_equivalents'
    assert engine.subject('现金') == 'cash_only'


@pytest.mark.parametrize('amount, blocked', [('0', False), ('3', True)])
def test_nonzero_other_equity_without_balance_sheet_counterpart_blocks(amount, blocked):
    config = load_rules()
    rule = next(r for r in config['rules'] if r['id'] == 'equity.balance_cross')
    graph = Graph(cells={'other': Cell('other', Decimal(amount), amount, Decimal(1), '其他', {})})
    equity = _Block('parent', 'equity_changes', 'main', 'equity', '2025', 'current',
                    [{'key': 'year_ending', 'raw': '四、本年年末余额', 'row_type': 'account',
                      'row_id': 'end', 'cells': {'other': 'other'}}], {'other': {'label': '2025年度 / 其他'}}, 'equity')
    balance = _Block('parent', 'balance_sheet', 'main', 'balance', '2025-12-31', 'current', [], {}, 'balance')
    engine = _Builder(graph, config)
    engine.blocks = [equity, balance]
    engine.equity_cross(rule, equity)
    assert bool(graph.skipped) is blocked
    if blocked:
        assert graph.skipped[0]['status'] == 'blocked'
        assert '其他权益' in graph.skipped[0]['reason']
        assert '资产负债表中没有对应科目' in graph.skipped[0]['reason']
