import pytest

from scripts.self_evolve import InputRejected, load_admitted_report
from src.reconciler import VALIDATION_POLICY_VERSION, build_graph, load_rules
from src.schema import (FinancialReport, FinancialStatement, LogicalStatement, Scope,
                        StatementKind, StatementRow, SupplementSubtable)
from src.validation_scope import logical_structure_blockers, retired_subtable_blockers


def report_with_rows(labels=(), subtype=None):
    return FinancialReport(markdown_file='synthetic', statements=[FinancialStatement(
        statement_id='supplement', scope=Scope.STANDALONE, kind=StatementKind.CASH_FLOW_SUPPLEMENT,
        title='补充资料', subtable_type=subtype,
        rows=[StatementRow(subject_raw=label, subject_normalized=label) for label in labels])])


@pytest.mark.parametrize('case', ['expected', 'logical', 'fragment', 'rows'])
def test_old_cash_composition_requires_phase_one_rerun(case, tmp_path):
    report = report_with_rows()
    if case == 'expected':
        report.expected_subtable_keys = ['standalone/cash_composition']
    elif case == 'logical':
        report.logical_statements = [LogicalStatement(logical_statement_id='supplement',
            scope=Scope.STANDALONE, kind=StatementKind.CASH_FLOW_SUPPLEMENT,
            subtables=[SupplementSubtable(identifier='composition', subtable_type='cash_composition')])]
    elif case == 'fragment':
        report.statements[0].subtable_type = 'cash_composition'
    else:
        report = report_with_rows(['一、现金', '库存现金', '可随时用于支付的银行存款',
                                   '二、现金等价物', '三、期末现金及现金等价物余额'])
    blockers = retired_subtable_blockers(report)
    assert blockers[0]['code'] == 'RETIRED_CASH_COMPOSITION'
    assert logical_structure_blockers(report) == blockers
    graph = build_graph(report)
    assert not graph.cells and not graph.equations
    assert graph.skipped[0]['rule_id'] == 'input.RETIRED_CASH_COMPOSITION'
    path = tmp_path / 'financial_report.json'
    path.write_text(report.model_dump_json())
    # Rejection is explicit even before ordinary delivery sidecar checks.
    with pytest.raises(InputRejected, match='重新识别'):
        load_admitted_report(path)


def test_raw_html_evidence_does_not_make_filtered_rows_retired():
    report = report_with_rows(['现金的期末余额', '减：现金的期初余额', '现金及现金等价物净增加额'], 'cash_change')
    report.statements[0].raw_table_html = '<table><tr><td>现金及现金等价物的构成</td></tr></table>'
    assert not retired_subtable_blockers(report)


def test_phase_three_has_no_policy_version_replay_gate():
    from src import phase3_input
    assert not hasattr(phase3_input, '_validate_current_period_policy')
    assert VALIDATION_POLICY_VERSION == 2


def test_cash_change_and_opening_checks_survive_retired_rule_removal():
    rules = load_rules()['rules']
    assert not any(rule.get('subtype') == 'cash_composition' or rule.get('other_subtype') == 'cash_composition'
                   for rule in rules)
    ids = {rule['id'] for rule in rules}
    assert {'supplement.cash_change', 'supplement.cash_increase_cross',
            'cash.opening_supplement_cross', 'cash.ending_supplement_cross'} <= ids
