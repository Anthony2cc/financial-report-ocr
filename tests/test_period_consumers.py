from types import SimpleNamespace

import pytest

from src.periods import parse_period, period_key, periods_match
from src.phase3_input import AdapterError
from src.reconciler import Graph, _Block, _Builder
from src.xls_adapter import Mapper, _period_display, _select_period_blocks


YTD = '2025-01-01/2025-09-30'
Q3 = '2025-07-01/2025-09-30'


def block(kind, period, role='current', subtype='main', scope='standalone'):
    return _Block(scope, kind, subtype, kind + ':' + str(period), period, role, [], {}, scope + '/' + kind)


def builder(*blocks):
    result = _Builder(Graph(), {'rules': []})
    result.blocks = list(blocks)
    return result


def test_cumulative_cross_table_match_preserves_start_date():
    cash = block('cash_flow', YTD)
    quarter, cumulative = block('income_statement', Q3), block('income_statement', YTD)
    assert builder(cash, quarter, cumulative).matching_block(cash, 'income_statement') is cumulative
    with pytest.raises(ValueError, match='无法唯一对应'):
        builder(cash, quarter).matching_block(cash, 'income_statement')


def test_stock_matches_interim_close_not_same_year_arbitrarily():
    equity = block('equity_changes', YTD)
    closing = block('balance_sheet', '2025-09-30')
    assert builder(equity, closing).matching_block(equity, 'balance_sheet') is closing
    with pytest.raises(ValueError, match='无法唯一对应'):
        builder(equity, block('balance_sheet', '2025-12-31')).matching_block(equity, 'balance_sheet')


def test_missing_comparative_stock_date_is_not_false_imbalance():
    equity = block('equity_changes', '2024-01-01/2024-09-30', 'prior')
    engine = builder(equity, block('balance_sheet', '2025-09-30'), block('balance_sheet', '2024-12-31', 'prior'))
    rule = {'id': 'equity.balance_cross', 'description': 'equity balance', 'other_kind': 'balance_sheet'}
    engine.equity_cross(rule, equity)
    assert not engine.g.equations
    assert engine.g.skipped[0]['status'] == 'not_applicable'


def test_current_equity_date_conflict_with_balance_sheet_still_blocks():
    equity = block('equity_changes', YTD)
    engine = builder(equity, block('balance_sheet', '2025-06-30'))
    rule = {'id': 'equity.balance_cross', 'description': 'equity balance', 'other_kind': 'balance_sheet'}
    with pytest.raises(ValueError, match='无法唯一对应'):
        engine.equity_cross(rule, equity)
    assert not engine.g.skipped


def test_unique_role_alignment_never_fabricates_unknown_dates():
    equity = block('equity_changes', YTD)
    closing = block('balance_sheet', None)
    assert builder(equity, closing).matching_block(equity, 'balance_sheet') is closing
    assert equity.period == YTD and closing.period is None
    assert builder(closing, equity).matching_block(closing, 'equity_changes') is equity


def test_same_period_in_other_scope_is_never_used():
    cash = block('cash_flow', YTD)
    with pytest.raises(ValueError, match='无法唯一对应'):
        builder(cash, block('income_statement', YTD, scope='consolidated')).matching_block(cash, 'income_statement')


def test_annual_representation_remains_compatible():
    assert periods_match('2024', '2024-01-01/2024-12-31')
    assert periods_match('2024', '2024年12月31日', allow_endpoint=True)
    assert not periods_match('2024', '2024-01-01/2024-09-30')
    assert period_key('2024年度') == period_key('2024-01-01/2024-12-31')
    assert parse_period('2025-02-30') is None


def test_export_uses_cumulative_intersection_to_choose_income_column():
    cash, equity = block('cash_flow', YTD), block('equity_changes', YTD)
    cumulative, quarter = block('income_statement', YTD), block('income_statement', Q3)
    closing = block('balance_sheet', '2025-09-30')
    groups = {('balance_sheet', 'main'): [closing], ('cash_flow', 'main'): [cash],
              ('equity_changes', 'main'): [equity], ('income_statement', 'main'): [quarter, cumulative]}
    selected = _select_period_blocks(groups)
    assert selected[('income_statement', 'main')] is cumulative
    assert selected[('balance_sheet', 'main')] is closing


def test_export_rejects_two_possible_intervals_until_explicitly_selected():
    groups = {('balance_sheet', 'main'): [block('balance_sheet', '2025-09-30')],
              ('income_statement', 'main'): [block('income_statement', Q3), block('income_statement', YTD)],
              ('cash_flow', 'main'): [block('cash_flow', Q3), block('cash_flow', YTD)]}
    with pytest.raises(AdapterError) as exc:
        _select_period_blocks(groups)
    assert exc.value.code == 'PERIOD_AMBIGUOUS'
    selected = _select_period_blocks(groups, YTD)
    assert selected[('income_statement', 'main')].period == YTD
    # An endpoint alone does not distinguish quarterly from cumulative values.
    with pytest.raises(AdapterError):
        _select_period_blocks(groups, '2025-09-30')


def test_export_does_not_mix_annual_and_interim_flows():
    groups = {('balance_sheet', 'main'): [block('balance_sheet', '2025-09-30')],
              ('income_statement', 'main'): [block('income_statement', '2025')],
              ('cash_flow', 'main'): [block('cash_flow', YTD)]}
    with pytest.raises(AdapterError):
        _select_period_blocks(groups)


def test_export_does_not_invent_start_date_for_instantaneous_income_column():
    groups = {('balance_sheet', 'main'): [block('balance_sheet', '2025-09-30')],
              ('income_statement', 'main'): [block('income_statement', '2025-09-30')],
              ('cash_flow', 'main'): [block('cash_flow', YTD)]}
    with pytest.raises(AdapterError):
        _select_period_blocks(groups)


def test_annual_workbook_keeps_stock_flow_alignment():
    groups = {('balance_sheet', 'main'): [block('balance_sheet', '2024-12-31')],
              ('income_statement', 'main'): [block('income_statement', '2024')],
              ('cash_flow', 'main'): [block('cash_flow', '2024-01-01/2024-12-31')]}
    assert len(_select_period_blocks(groups, '2024')) == 3


@pytest.mark.parametrize(('source', 'expected'), [
    ('截至2024年12月31日止年度', '2024-01-01/2024-12-31'),
    ('截至2025年9月30日止三个月期间', '2025-07-01/2025-09-30'),
    ('截至2025年9月30日止六个月期间', '2025-04-01/2025-09-30'),
    ('截至2025年9月30日止九个月期间', '2025-01-01/2025-09-30'),
    ('2024年末', '2024-12-31'),
    ('2024年2月末', '2024-02-29'),
    ('2024.12.31', '2024-12-31'),
    ('2024.01.01-2024.09.30', '2024-01-01/2024-09-30'),
    ('2025年1~9月', '2025-01-01/2025-09-30'),
    ('2024年度金额', '2024-01-01/2024-12-31'),
    ('2025年1-9月发生额', '2025-01-01/2025-09-30'),
    ('2024年末余额', '2024-12-31'),
])
def test_parse_period_supports_audit_and_abbreviated_headers(source, expected):
    parsed = parse_period(source)
    assert parsed is not None
    actual = parsed.start.isoformat() if parsed.instantaneous else parsed.start.isoformat() + '/' + parsed.end.isoformat()
    if parsed.instantaneous:
        actual = parsed.end.isoformat()
    assert actual == expected


def test_export_unique_role_fallback_keeps_unknown_period_and_rejects_ambiguity():
    groups = {('balance_sheet', 'main'): [block('balance_sheet', '2024-12-31')],
              ('income_statement', 'main'): [block('income_statement', None)],
              ('cash_flow', 'main'): [block('cash_flow', None)]}
    selected = _select_period_blocks(groups)
    assert selected[('cash_flow', 'main')].period is None
    groups[('cash_flow', 'main')].append(block('cash_flow', '2024', subtype='duplicate'))
    with pytest.raises(AdapterError) as exc:
        _select_period_blocks(groups)
    assert exc.value.code == 'PERIOD_AMBIGUOUS'


def test_export_role_only_fallback_never_mixes_quarter_and_cumulative_flows():
    groups = {('balance_sheet', 'main'): [block('balance_sheet', '2025-09-30')],
              ('income_statement', 'main'): [block('income_statement', Q3)],
              ('cash_flow', 'main'): [block('cash_flow', YTD)],
              ('equity_changes', 'main'): [block('equity_changes', None)]}
    with pytest.raises(AdapterError) as exc:
        _select_period_blocks(groups)
    assert exc.value.code == 'PERIOD_AMBIGUOUS'


@pytest.mark.parametrize(('period', 'label', 'cycle'), [
    ('2022', '2022年', '年报'),
    ('2025-01-01/2025-06-30', '2025年1-6月', '半年报'),
    (YTD, '2025年1-9月', '季报'),
    (Q3, '2025年7-9月', '季报'),
])
def test_export_labels_state_actual_period(period, label, cycle):
    assert _period_display(period) == (label, cycle)


def test_export_period_metadata_retains_source_column_evidence():
    mapper = Mapper.__new__(Mapper)
    mapper.period, mapper.scope, mapper.diagnostics = YTD, 'parent', []
    mapper.bundle = SimpleNamespace(registration={'source_pdf': 'source.pdf', 'source_pdf_sha256': 'abc'})
    mapper.blocks = {('cash_flow', 'main'): SimpleNamespace(
        identifier='cash:current', period=YTD, fragment_ids=['table_3'], columns=[SimpleNamespace(
            label='2025年1-9月', period=YTD, period_evidence=['explicit_header:2025年1-9月'])])}
    metadata = {(e['sheet'], e['address']): e for e in mapper.period_metadata()}
    assert metadata[('报表基本信息', 'B4')]['value'] == '季报'
    assert metadata[('报表基本信息', 'D4')]['value'] == '母公司报表'
    assert metadata[('利润表', 'A1')]['value'] == '利润表第[2025年1-9月]期'
    source = metadata[('利润表', 'A1')]['derived_evidence']['blocks'][0]
    assert source['fragment_ids'] == ['table_3']
    assert source['columns'][0]['period_evidence'] == ['explicit_header:2025年1-9月']
