from decimal import Decimal

import pytest

from scripts import self_evolve
from src import reconciler
from src.reconciler import Cell, Equation, Graph


@pytest.mark.parametrize('extra_issue,expected', [
    (None, True),
    ({'rule_id': 'input.amount', 'description': '金额未确认', 'status': 'blocked',
      'reason': '金额无法解析', 'suspect_cells': []}, False),
])
def test_supplement_warning_allows_balanced_main_tables_but_not_amount_blockers(monkeypatch, extra_issue, expected):
    graph = Graph(
        cells={key: Cell(key, Decimal('100'), '100', Decimal('1'), key, {}) for key in ('a', 'b')},
        equations=[Equation('identity', 'bs.identity', '平衡校验',
                            {'a': Decimal('1'), 'b': Decimal('-1')}, 'b')],
        skipped=[{'rule_id': 'input.supplement_unconfirmed', 'status': 'warning',
                  'description': '补充资料未确认', 'reason': '已选页没有目标表', 'suspect_cells': []}],
    )
    if extra_issue:
        graph.skipped.append(extra_issue)
    from src.schema import FinancialReport
    monkeypatch.setattr(self_evolve, 'load_admitted_report', lambda _: (FinancialReport(markdown_file='synthetic'), {}))
    monkeypatch.setattr(reconciler, 'build_graph', lambda *_args, **_kwargs: graph)
    payload = self_evolve.evaluate_report('synthetic.json', 'rules')
    assert payload['summary']['all_balanced'] is expected
    assert any(item['rule_id'] == 'input.supplement_unconfirmed' for item in payload['diagnostics'])
