from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.biff8_writer import build_workbook, coordinates
from src.reconciler import Cell, Equation, Graph
from src.xls_adapter import Mapper, _cell_id
from src.xls_validation import validate_workbook


TEMPLATE = Path(__file__).resolve().parents[1] / '报表模板.xls'
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason='Registered local BIFF8 template is not installed')


def _entry(address, value, check=False, source=None):
    return {'sheet': '现金流量表', 'address': address, 'value': str(value),
            'sources': [] if source is None else [{'cell_id': source}],
            'status': 'check_formula' if check else 'write', 'check_only': check,
            'tolerance_yuan': '0.01'}


def _cashflow_mapper():
    amounts, graph_cells, rows = {}, {}, []

    def source(label, amount, index):
        ref = SimpleNamespace(fragment_id='cash-sign-export', fragment_row_index=index,
            cell=SimpleNamespace(column_identifier='current', row_subject=label,
                source=SimpleNamespace(table_column_index=2, table_row_index=index)))
        identity = _cell_id(ref)
        value = Decimal(str(amount))
        amounts[identity] = value
        graph_cells[identity] = Cell(identity, value, str(value), Decimal(1), label, {})
        rows.append({'row': SimpleNamespace(row_type='account', subject_raw=label,
                                            cells={'current': ref}),
                     'subject': label, 'context': 'operating', 'classification': None})
        return ref

    inflow_total = source('经营活动现金流入小计', '1000', 0)
    sales_receipt = source('销售商品、提供劳务收到的现金', '600', 1)
    other_receipt = source('收到其他与经营活动有关的现金', '400', 2)
    goods_payment = source('购买商品、接受劳务支付的现金', '-300', 3)
    employee_payment = source('支付给职工以及为职工支付的现金', '-200', 4)
    outflow_total = source('经营活动现金流出小计', '-500', 5)
    operating_net = source('经营活动产生的现金流量净额', '500', 6)

    inflow_id, sales_id, other_id = map(_cell_id, (inflow_total, sales_receipt, other_receipt))
    goods_id, employee_id, outflow_id = map(_cell_id, (goods_payment, employee_payment, outflow_total))
    net_id = _cell_id(operating_net)
    graph = Graph(cells=graph_cells, equations=[
        Equation('operating-outflow-details', 'cash.operating_outflow_details', '',
                 {outflow_id: Decimal(-1), goods_id: Decimal(1), employee_id: Decimal(1)},
                 outflow_id,
                 metadata={'scope': 'consolidated', 'kind': 'cash_flow', 'period_role': 'current'}),
        Equation('operating-net', 'cash.operating_net', '',
                 {inflow_id: Decimal(1), outflow_id: Decimal(1), net_id: Decimal(-1)},
                 net_id,
                 metadata={'scope': 'consolidated', 'kind': 'cash_flow', 'period_role': 'current'}),
    ])
    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(effective={})
    mapper.scope = 'consolidated'
    mapper.aliases = {}
    mapper._sign_inference_graph = graph
    mapper.value = lambda ref, dimension='yuan': amounts[_cell_id(ref)]
    mapper.rows = {('cash_flow', 'main'): rows}
    return mapper, {
        'inflow_id': inflow_id,
        'inflow_sources': (sales_receipt, other_receipt),
        'outflow_sources': (goods_payment, employee_payment),
        'outflow_ids': {goods_id, employee_id},
        'outflow_total_id': outflow_id,
    }


def test_positive_receipts_do_not_hide_bracketed_cash_outflows_in_template(tmp_path):
    mapper, refs = _cashflow_mapper()

    assert mapper._negative_cash_outflow_cells() == refs['outflow_ids'] | {refs['outflow_total_id']}
    sign_by_id = {
        _cell_id(ref): mapper._template_sign_adjustment('cash_flow', 'main',
            next(row for row in mapper.rows[('cash_flow', 'main')]
                 if ref in row['row'].cells.values()), ref)
        for ref in (*refs['inflow_sources'], *refs['outflow_sources'])
    }
    assert all(sign_by_id[_cell_id(ref)] == Decimal(1) for ref in refs['inflow_sources'])
    assert all(sign_by_id[_cell_id(ref)] == Decimal(-1) for ref in refs['outflow_sources'])

    updates = {}
    entries = []

    def write(address, value, source=None):
        updates[(3, *coordinates(address))] = Decimal(str(value))
        entries.append(_entry(address, value, source=source))

    for ref, address in zip(refs['inflow_sources'], ('C5', 'C7')):
        write(address, mapper.value(ref), _cell_id(ref))
    for ref, address in zip(refs['outflow_sources'], ('C9', 'C10')):
        row = next(row for row in mapper.rows[('cash_flow', 'main')]
                   if ref in row['row'].cells.values())
        amount = mapper.value(ref) * mapper._template_sign_adjustment('cash_flow', 'main', row, ref)
        write(address, amount, _cell_id(ref))

    outflow_total_row = next(row for row in mapper.rows[('cash_flow', 'main')]
                             if refs['outflow_total_id'] in {
                                 _cell_id(ref) for ref in row['row'].cells.values()})
    outflow_total = mapper.value(next(ref for ref in outflow_total_row['row'].cells.values()
                                      if _cell_id(ref) == refs['outflow_total_id']))
    outflow_total_template_value = outflow_total * mapper._template_sign_adjustment(
        'cash_flow', 'main', outflow_total_row,
        next(ref for ref in outflow_total_row['row'].cells.values()
             if _cell_id(ref) == refs['outflow_total_id']))
    entries.extend([
        _entry('C8', '1000', check=True, source=refs['inflow_id']),
        _entry('C13', outflow_total_template_value, check=True, source=refs['outflow_total_id']),
        _entry('C14', '500', check=True),
    ])
    output = tmp_path / 'cash_outflow_sign_formula_check.xls'
    contents, _ = build_workbook(TEMPLATE, updates)
    output.write_bytes(contents)
    result = validate_workbook(TEMPLATE, output, {
        'entries': entries, 'metadata': [], 'source_all_balanced': True, 'tolerance_yuan': '0.01'})

    assert result['integrity_pass'], result['errors']
    assert not result['formula_mismatches']
    assert all(item['status'] == 'match' for item in result['formula_comparisons'])


def test_marked_financing_detail_inherits_proven_negative_outflow_sign():
    mapper, refs = _cashflow_mapper()
    parent = SimpleNamespace(fragment_id='cash-sign-export', fragment_row_index=98,
        cell=SimpleNamespace(column_identifier='current', row_subject='分配股利、利润或偿付利息支付的现金',
            source=SimpleNamespace(table_column_index=2, table_row_index=98)))
    mapper.rows[('cash_flow', 'main')].append({'row': SimpleNamespace(
        row_type='account', subject_raw='分配股利、利润或偿付利息支付的现金', cells={'current': parent}),
        'subject': '分配股利.利润或偿付利息支付的现金', 'context': 'financing', 'classification': None})
    child = SimpleNamespace(fragment_id='cash-sign-export', fragment_row_index=99,
        cell=SimpleNamespace(column_identifier='current', row_subject='其中：子公司支付给少数股东的股利、利润',
            source=SimpleNamespace(table_column_index=2, table_row_index=99)))
    child_id = _cell_id(child)
    mapper.rows[('cash_flow', 'main')].append({'row': SimpleNamespace(
        row_type='account', subject_raw='其中：子公司支付给少数股东的股利、利润', cells={'current': child}),
        'subject': '子公司支付给少数股东的股利、利润', 'context': 'financing', 'classification': None})
    mapper.config = {'presentation_children': {'cash_flow': {
        '分配股利、利润或偿付利息支付的现金': ['子公司支付给少数股东的股利、利润']}}}
    mapper.value = lambda ref, dimension='yuan': Decimal('-10') if _cell_id(ref) == child_id else Decimal('-300')
    mapper._negative_cash_outflow_cells = lambda: {_cell_id(parent)}
    child_row = mapper.rows[('cash_flow', 'main')][-1]
    assert mapper._template_sign_adjustment('cash_flow', 'main', child_row, child) == Decimal(-1)
