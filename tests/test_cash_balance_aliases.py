import json
from decimal import Decimal
from pathlib import Path

import pytest

from src.reconciler import Cell, Graph, _Block, _Builder, evaluate, load_rules
from src.schema import SourceLocation, TextEvidence
from src.xls_adapter import AdapterError, Mapper, audit_number_line, normalize


@pytest.mark.parametrize('with_de', [True, False])
def test_annual_cash_captions_generate_complete_cross_table_equations(with_de):
    config = load_rules()
    wanted = {'cash.opening_supplement_cross', 'cash.ending_supplement_cross', 'supplement.cash_change'}
    config['rules'] = [r for r in config['rules'] if r['id'] in wanted]
    graph, de = Graph(), '的' if with_de else ''
    engine = _Builder(graph, config)
    def make(kind, subtype, entries):
        rows = []
        for index, (label, amount) in enumerate(entries):
            identity = f'{kind}:{index}'
            graph.cells[identity] = Cell(identity, Decimal(amount), amount, Decimal(1), label, {})
            rows.append({'key': engine.subject(label), 'raw': label, 'row_type': 'account',
                         'row_id': identity, 'cells': {'current': identity}})
        return _Block('standalone', kind, subtype, kind, '2022', 'current', rows, {}, kind)
    cash = make('cash_flow', 'main', [('年初现金及现金等价物余额', '150'),
                                    ('年末现金及现金等价物余额', '125')])
    supplement = make('cash_flow_supplement', 'cash_change', [
        (f'现金{de}年末余额', '100'), (f'减：现金{de}年初余额', '120'),
        (f'加：现金等价物{de}年末余额', '25'), (f'减：现金等价物{de}年初余额', '30'),
        ('现金及现金等价物净增加额', '-25')])
    engine.blocks = [cash, supplement]
    engine.apply()
    assert not graph.skipped
    assert len(graph.equations) == 3
    assert all(result['status'] == 'balanced' for result in evaluate(graph))
    assert engine.subject('现金的年末余额') != engine.subject('现金等价物的年末余额')


def test_cash_year_aliases_also_map_to_existing_xls_targets():
    mapping = json.loads(Path('rules/cas_mapping.json').read_text())
    mapper = Mapper.__new__(Mapper)
    mapper.aliases = {normalize(k): normalize(v) for k, v in mapping['aliases'].items()}
    cases = [('现金的年末余额', 'cash_flow_supplement.cash_change.C71'),
             ('减：现金年初余额', 'cash_flow_supplement.cash_change.C72'),
             ('加：现金等价物的年末余额', 'cash_flow_supplement.cash_change.C73'),
             ('减：现金等价物年初余额', 'cash_flow_supplement.cash_change.C74'),
             ('现金及现金等价物净增加/(减少)额', 'cash_flow.main.C40'),
             ('现金及现金等价物净增加（减少）额', 'cash_flow_supplement.cash_change.C76'),
             ('取得投资收益所收到的现金', 'cash_flow.main.C17'),
             ('取得借款所收到的现金', 'cash_flow.main.C30')]
    for label, rule_id in cases:
        rule = next(r for r in mapping['rules'] if r['id'] == rule_id)
        assert mapper.canonical(label) in {mapper.canonical(s) for term in rule['terms'] for s in term['subjects']}


@pytest.mark.parametrize('raw', ['ABCD/2025XYZ12345', '审计报告\nABCD/2025XYZ12345',
                               '审计报告 ABCD/2025XYZ12345 示例有限公司'])
def test_slash_audit_code_survives_export(raw):
    evidence = TextEvidence(raw_text=raw, source=SourceLocation(original_pdf_page_no=2))
    value, _ = audit_number_line('ABCD/2025XYZ12345', evidence,
                                {'source_pdf': 'source.pdf', 'source_pdf_sha256': 'abc'})
    assert value == 'ABCD/2025XYZ12345'


def test_current_audit_code_is_not_locked_to_old_evidence():
    evidence = TextEvidence(raw_text='ABCD/2025XYZ12345', source=SourceLocation(original_pdf_page_no=2))
    value, _ = audit_number_line('ABCD/2025XYZ99999', evidence, {'source_pdf': 'missing-scan.pdf'})
    assert value == 'ABCD/2025XYZ99999'
