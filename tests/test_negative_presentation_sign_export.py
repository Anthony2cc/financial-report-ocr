import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.biff8_writer import build_workbook, coordinates
from src.reconciler import Cell, Equation, Graph
from src.xls_adapter import Mapper, _cell_id, _rows, normalize
from src.xls_validation import validate_workbook


TEMPLATE = Path(__file__).resolve().parents[1] / '报表模板.xls'
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason='Registered local BIFF8 template is not installed')


def _entry(sheet, address, value, check=False):
    return {'sheet': sheet, 'address': address, 'value': str(value), 'sources': [],
            'status': 'check_formula' if check else 'write', 'check_only': check,
            'tolerance_yuan': '0.01'}


def _negative_presentation_mapper():
    amounts, refs, graph_cells = {}, {}, {}

    def row(ref, subject, context=''):
        return {'row': SimpleNamespace(row_type='account', subject_raw=subject, cells={'current': ref}),
                'subject': subject, 'context': context}

    def source(label, amount, index):
        ref = SimpleNamespace(fragment_id='negative-pres-2025', fragment_row_index=index,
            cell=SimpleNamespace(column_identifier='current', row_subject=label,
                source=SimpleNamespace(table_column_index=2, table_row_index=index)))
        identity = _cell_id(ref)
        value = Decimal(str(amount))
        amounts[identity] = value
        refs[label, index] = ref
        graph_cells[identity] = Cell(identity, value, str(value), Decimal(1), label, {})
        return ref

    income_costs = [
        ('营业成本', '-300000.00'),
        ('税金及附加', '-10000.00'),
        ('销售费用', '-30000.00'),
        ('管理费用', '-100000.00'),
        ('研发费用', '-150000.00'),
        ('财务费用', '-10000.00'),
    ]
    cost_total = source('营业总成本', '-600000.00', 0)
    cost_total_id = _cell_id(cost_total)
    cost_refs = [source(label, amount, index + 1) for index, (label, amount) in enumerate(income_costs)]
    cost_rows = [row(ref, label, 'costs') for ref, (label, _) in zip(cost_refs, income_costs)]
    cost_ids = [_cell_id(ref) for ref in cost_refs]
    revenue = source('营业收入', '500000.00', 11)
    operating_profit = source('营业利润', '-100000.00', 12)
    profit_total = source('利润总额', '-100970.00', 8)
    tax = source('减:所得税费用', '970.00', 9)
    net_profit = source('净利润', '-100000.00', 10)
    profit_id, tax_id, net_id = map(_cell_id, (profit_total, tax, net_profit))

    cash_flow_rows, cash_flow_equations, cash_refs = [], [], {}
    activity_data = [
        ('经营', 'operating', '84000.00', '-12000.00', [
            ('购买商品、接受劳务支付的现金', '-30000.00'),
            ('支付给职工以及为职工支付的现金', '-31000.00'),
            ('支付的各项税费', '-1000.00'),
            ('支付其他与经营活动有关的现金', '-34000.00'),
        ]),
        ('投资', 'investing', '491000.00', '11000.00', [
            ('购建固定资产、无形资产和其他长期资产支付的现金', '-12000.00'),
            ('投资支付的现金', '-18000.00'),
            ('支付其他与投资活动有关的现金', '-450000.00'),
        ]),
        ('筹资', 'financing', '10000.00', '-13000.00', [
            ('偿还债务支付的现金', '-18000.00'),
            ('分配股利、利润或偿付利息所支付的现金', '-2000.00'),
            ('支付其他与筹资活动有关的现金', '-3000.00'),
        ]),
    ]
    index = 20
    for activity_label, context, inflow_amount, net_amount, details in activity_data:
        inflow = source(f'{activity_label}活动现金流入小计', inflow_amount, index)
        index += 1
        cash_flow_rows.append(row(inflow, f'{activity_label}活动现金流入小计', context))
        detail_refs = []
        for label, amount in details:
            ref = source(label, amount, index)
            index += 1
            detail_refs.append(ref)
            cash_flow_rows.append(row(ref, label, context))
        outflow_total = source(f'{activity_label}活动现金流出小计',
                               str(sum((Decimal(amount) for _, amount in details), Decimal(0))), index)
        index += 1
        net = source(f'{activity_label}活动产生的现金流量净额', net_amount, index)
        index += 1
        cash_flow_rows.append(row(outflow_total, f'{activity_label}活动现金流出小计', context))
        inflow_id, total_id, net_id_for_activity = map(_cell_id, (inflow, outflow_total, net))
        detail_ids = [_cell_id(ref) for ref in detail_refs]
        cash_flow_equations.extend([
            Equation(f'{context}-details', f'cash.{context}_outflow_details', '',
                     {total_id: Decimal(1), **{identity: Decimal(-1) for identity in detail_ids}}, total_id,
                     metadata={'scope': 'consolidated', 'kind': 'cash_flow', 'period_role': 'current'}),
            Equation(f'{context}-net', f'cash.{context}_net', '',
                     {inflow_id: Decimal(-1), total_id: Decimal(-1), net_id_for_activity: Decimal(1)},
                     net_id_for_activity,
                     metadata={'scope': 'consolidated', 'kind': 'cash_flow', 'period_role': 'current'}),
        ])
        cash_refs[context] = detail_refs

    opening_cash = source('减:现金的上年年末余额', '-50000.00', 60)
    ending_cash = source('现金的期末余额', '36010.00', 61)
    cash_change = source('现金及现金等价物净增加/(减少)额', '-13990.00', 62)
    opening_id, ending_id, change_id = map(_cell_id, (opening_cash, ending_cash, cash_change))

    graph = Graph(cells=graph_cells, equations=[
        Equation('cost-details', 'income.cost_details', '',
                 {cost_total_id: Decimal(1), **{identity: Decimal(-1) for identity in cost_ids}}, cost_total_id,
                 metadata={'scope': 'consolidated', 'kind': 'income_statement', 'period_role': 'current'}),
        Equation('operating-profit', 'income.operating_profit', '',
                 {_cell_id(revenue): Decimal(1), cost_total_id: Decimal(1),
                  _cell_id(operating_profit): Decimal(-1)}, _cell_id(operating_profit),
                 metadata={'scope': 'consolidated', 'kind': 'income_statement', 'period_role': 'current'}),
        Equation('net-profit', 'income.net_profit', '',
                 {profit_id: Decimal(-1), tax_id: Decimal(1), net_id: Decimal(1)}, net_id,
                 metadata={'scope': 'consolidated', 'kind': 'income_statement', 'period_role': 'current',
                           'printed_negative_deduction_cells': [tax_id]}),
        *cash_flow_equations,
        Equation('cash-change', 'supplement.cash_change', '',
                 {ending_id: Decimal(-1), opening_id: Decimal(-1), change_id: Decimal(1)}, change_id,
                 metadata={'scope': 'consolidated', 'kind': 'cash_flow_supplement', 'period_role': 'current'}),
    ])
    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(effective={})
    mapper.scope = 'consolidated'
    mapper.aliases = {}
    mapper._sign_inference_graph = graph
    mapper.value = lambda ref, dimension='yuan': amounts[_cell_id(ref)]
    mapper.rows = {
        ('income_statement', 'main'): [{**row(cost_total, '营业总成本', 'costs'), 'subject': '营业总成本'},
            *cost_rows, row(tax, '减:所得税费用') | {'subject': '所得税费用'}],
        ('cash_flow', 'main'): cash_flow_rows,
    }
    return mapper, cost_rows, cost_refs, tax, {'operating': cash_refs['operating'],
        'investing': cash_refs['investing'], 'financing': cash_refs['financing']}, opening_cash


def test_bracketed_cost_cash_and_opening_signs_are_confirmed():
    mapper, cost_rows, cost_refs, tax, cash_refs, opening_cash = _negative_presentation_mapper()
    assert mapper._negative_cost_presentation()
    for row, ref in zip(cost_rows, cost_refs):
        assert mapper._template_sign_adjustment('income_statement', 'main', row, ref) == Decimal(-1)
    tax_row = mapper.rows[('income_statement', 'main')][-1]
    assert mapper._template_sign_adjustment('income_statement', 'main', tax_row, tax) == Decimal(-1)

    for rows in cash_refs.values():
        for ref in rows:
            row = next(row for row in mapper.rows[('cash_flow', 'main')]
                       if row['row'].subject_raw == ref.cell.row_subject)
            assert mapper._template_sign_adjustment('cash_flow', 'main', row, ref) == Decimal(-1)
    opening_row = {'row': SimpleNamespace(subject_raw='减:现金的上年年末余额'),
                   'subject': '现金的期初余额', 'context': ''}
    assert mapper._template_sign_adjustment('cash_flow_supplement', 'cash_change',
                                             opening_row, opening_cash) == Decimal(-1)


def test_equation_sign_inference_accepts_rounding_within_one_cent():
    expense_id, net_id = 'expense', 'net'
    graph = Graph(cells={
        expense_id: Cell(expense_id, Decimal('100.00'), '100.00', Decimal(1), '所得税费用', {}),
        net_id: Cell(net_id, Decimal('100.005'), '100.005', Decimal(1), '净利润', {}),
    }, equations=[Equation(
        'net-profit', 'income.net_profit', '',
        {expense_id: Decimal(-1), net_id: Decimal(1)}, net_id,
        metadata={'scope': 'consolidated', 'kind': 'income_statement', 'period_role': 'current',
                  'tolerance_yuan': '0.01'},
    )])
    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(effective={})
    mapper.scope = 'consolidated'
    mapper._sign_inference_graph = graph

    assert mapper._unique_equation_sign(expense_id, {'income_statement'}) == -1


@pytest.mark.parametrize('printed_profit', ['45', '55'])
@pytest.mark.parametrize('old_loss_coefficient', [Decimal(-1), Decimal(1)])
@pytest.mark.parametrize('equation_orientation', [Decimal(-1), Decimal(1)])
def test_inferred_impairment_sign_matches_recalculated_biff8_template(
        tmp_path, printed_profit, old_loss_coefficient, equation_orientation):
    amounts = {'revenue': '100', 'cost': '50', 'loss': '5', 'profit': printed_profit}
    coefficients = {'revenue': Decimal(1), 'cost': Decimal(-1),
                    'loss': old_loss_coefficient, 'profit': Decimal(-1)}
    graph = Graph(cells={
        identifier: Cell(identifier, Decimal(value), value, Decimal(1), identifier, {})
        for identifier, value in amounts.items()
    }, equations=[Equation('operating', 'income.operating_profit', '',
        {identifier: coefficient * equation_orientation
         for identifier, coefficient in coefficients.items()}, 'profit',
        metadata={'scope': 'standalone', 'kind': 'income_statement', 'period_role': 'current'})])
    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(effective={})
    mapper.scope = 'standalone'
    mapper._sign_inference_graph = graph
    sign = mapper._unique_income_loss_sign('loss')
    assert sign is not None
    inputs = {'C4': Decimal(100), 'C5': Decimal(50), 'C10': Decimal(5) * sign}
    updates = {(2, *coordinates(address)): value for address, value in inputs.items()}
    contents, _ = build_workbook(TEMPLATE, updates)
    output = tmp_path / 'impairment_direction.xls'
    output.write_bytes(contents)
    plan = {'entries': [_entry('利润表', address, value) for address, value in inputs.items()]
            + [_entry('利润表', 'C16', printed_profit, check=True)],
            'metadata': [], 'source_all_balanced': True, 'tolerance_yuan': '0.01'}
    checked = validate_workbook(TEMPLATE, output, plan)
    assert checked['integrity_pass'], checked['errors']
    assert not checked['formula_mismatches']


def test_negative_cost_details_without_total_are_confirmed_and_reversed_for_template():
    amounts, refs, cells = {}, {}, {}

    def source(subject, amount, index):
        ref = SimpleNamespace(fragment_id='no-cost-total', fragment_row_index=index,
            cell=SimpleNamespace(column_identifier='current', row_subject=subject,
                source=SimpleNamespace(table_column_index=2, table_row_index=index)))
        identity = _cell_id(ref)
        value = Decimal(amount)
        amounts[identity] = value
        refs[subject] = ref
        cells[identity] = Cell(identity, value, str(value), Decimal(1), subject, {})
        return ref

    revenue = source('营业收入', '100', 0)
    expenses = [source(name, amount, index + 1) for index, (name, amount) in enumerate([
        ('营业成本', '-40'), ('税金及附加', '-5'), ('销售费用', '-5'), ('管理费用', '-10')])]
    operating_profit = source('营业利润', '40', 5)
    equation = Equation('operating-profit', 'income.operating_profit', '',
        {_cell_id(revenue): Decimal(1), **{_cell_id(ref): Decimal(1) for ref in expenses},
         _cell_id(operating_profit): Decimal(-1)}, _cell_id(operating_profit),
        metadata={'scope': 'consolidated', 'kind': 'income_statement', 'period_role': 'current'})

    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(effective={})
    mapper.scope = 'consolidated'
    mapper._sign_inference_graph = Graph(cells=cells, equations=[equation])
    mapper.aliases = {}
    mapper.value = lambda ref, dimension='yuan': amounts[_cell_id(ref)]
    mapper.rows = {('income_statement', 'main'): [
        {'row': SimpleNamespace(row_type='account', subject_raw=subject, cells={'current': ref}),
         'subject': subject, 'context': 'costs'}
        for subject, ref in zip(('营业成本', '税金及附加', '销售费用', '管理费用'), expenses)
    ]}

    assert mapper._negative_cost_presentation()
    for row, ref in zip(mapper.rows[('income_statement', 'main')], expenses):
        assert mapper._template_sign_adjustment('income_statement', 'main', row, ref) == Decimal(-1)


def test_negative_outflow_without_subtotal_recalculates_in_biff8_template(tmp_path):
    outflow_ref = SimpleNamespace(fragment_id='outflow-no-subtotal', fragment_row_index=1,
        cell=SimpleNamespace(column_identifier='current', row_subject='购买商品、接受劳务支付的现金'))
    outflow_id = _cell_id(outflow_ref)
    amounts = {'inflow': Decimal(100), outflow_id: Decimal(-60), 'net': Decimal(40)}
    graph = Graph(cells={identifier: Cell(identifier, amount, str(amount), Decimal(1), identifier, {})
        for identifier, amount in amounts.items()}, equations=[Equation(
        'cash-operating', 'cash.operating_net', '',
        {'inflow': Decimal(1), outflow_id: Decimal(1), 'net': Decimal(-1)}, 'net',
        metadata={'scope': 'standalone', 'kind': 'cash_flow', 'period_role': 'current'})])
    outflow_row = {'row': SimpleNamespace(row_type='account',
        subject_raw='购买商品、接受劳务支付的现金', cells={'current': outflow_ref}),
        'subject': '购买商品、接受劳务支付的现金', 'context': 'operating'}
    mapper = Mapper.__new__(Mapper)
    mapper.bundle = SimpleNamespace(effective={})
    mapper.scope = 'standalone'
    mapper.aliases = {}
    mapper._sign_inference_graph = graph
    mapper.value = lambda ref, dimension='yuan': amounts[_cell_id(ref)]
    mapper.rows = {('cash_flow', 'main'): [outflow_row]}
    sign = mapper._template_sign_adjustment('cash_flow', 'main', outflow_row, outflow_ref)
    assert sign == -1
    inputs = {'C5': Decimal(100), 'C10': Decimal(-60) * sign}
    updates = {(3, *coordinates(address)): value for address, value in inputs.items()}
    contents, _ = build_workbook(TEMPLATE, updates)
    output = tmp_path / 'outflow_no_subtotal.xls'
    output.write_bytes(contents)
    plan = {'entries': [_entry('现金流量表', address, value) for address, value in inputs.items()]
            + [_entry('现金流量表', 'C14', '40', check=True)],
            'metadata': [], 'source_all_balanced': True, 'tolerance_yuan': '0.01'}
    checked = validate_workbook(TEMPLATE, output, plan)
    assert checked['integrity_pass'], checked['errors']
    assert not checked['formula_mismatches']


def test_finance_income_and_usage_cash_flow_activity_are_classified():
    rows = []
    for index, subject in enumerate(('财务收入', '利息收入')):
        ref = SimpleNamespace(fragment_id='contexts', fragment_row_index=index,
            cell=SimpleNamespace(column_identifier='current', source=SimpleNamespace(table_column_index=1)))
        rows.append(SimpleNamespace(subject_raw=subject, row_type='account', cells={'current': ref}))
    block = SimpleNamespace(rows=rows)

    mapped = _rows(block, 'income_statement')
    assert [row['context'] for row in mapped] == ['finance_detail', 'finance_detail']
    finance_income_rule = next(rule for rule in json.loads((Path(__file__).resolve().parents[1] /
        'rules/cas_mapping.json').read_text())['rules'] if rule['id'] == 'income_statement.main.C9')
    assert {'财务收入', '财务净收入', '财务收益'} == {
        subject for term in finance_income_rule['terms'] for subject in term['subjects']
        if term.get('coefficient') == -1}

    cash_ref = SimpleNamespace(fragment_id='contexts', fragment_row_index=2,
        cell=SimpleNamespace(column_identifier='current', source=SimpleNamespace(table_column_index=1)))
    cash_block = SimpleNamespace(rows=[SimpleNamespace(subject_raw='投资活动使用的现金流量',
        row_type='account', cells={'current': cash_ref})])
    cash_flow = _rows(cash_block, 'cash_flow')
    assert cash_flow[0]['context'] == 'investing'


@pytest.mark.parametrize('subject', ['信用减值损失转回/(计提)', '资产减值损失(计提)/转回'])
def test_impairment_reversal_over_provision_caption_uses_template_direction(subject):
    mapper = Mapper.__new__(Mapper)
    mapper.aliases = {}
    ref = SimpleNamespace(fragment_id='impairment', fragment_row_index=1,
        cell=SimpleNamespace(column_identifier='current'))
    row = {'row': SimpleNamespace(subject_raw=subject), 'subject': normalize(subject), 'context': ''}
    mapper.value = lambda _ref, dimension='yuan': Decimal('25')

    assert mapper._template_sign_adjustment('income_statement', 'main', row, ref) == Decimal(-1)


def test_negative_presentation_amounts_recalculate_in_real_biff8_template(tmp_path):
    mapper, cost_rows, cost_refs, tax, cash_refs, opening_cash = _negative_presentation_mapper()
    updates, entries = {}, []
    written = set()

    def write(sheet, address, value):
        value = Decimal(str(value))
        key = (sheet, address)
        assert key not in written, f'duplicate template input: {sheet}!{address}'
        written.add(key)
        updates[(2 if sheet == '利润表' else 3, *coordinates(address))] = value
        entries.append(_entry(sheet, address, value))

    cost_values = []
    for row, ref in zip(cost_rows, cost_refs):
        sign = mapper._template_sign_adjustment('income_statement', 'main', row, ref)
        cost_values.append(mapper.value(ref) * sign)
    write('利润表', 'C4', '500000.00')
    for index, address in enumerate(('C5', 'C6', 'C7')):
        write('利润表', address, cost_values[index])
    # The legacy template combines management and R&D expenses in C8.
    write('利润表', 'C8', cost_values[3] + cost_values[4])
    write('利润表', 'C9', cost_values[5])
    write('利润表', 'C10', '1000.00')
    write('利润表', 'C12', '-1000.00')
    write('利润表', 'C14', '-100.00')
    write('利润表', 'C15', '1100.00')
    write('利润表', 'C17', '50.00')
    write('利润表', 'C18', '20.00')
    write('利润表', 'C21', mapper.value(tax) * mapper._template_sign_adjustment(
        'income_statement', 'main', mapper.rows[('income_statement', 'main')][-1], tax))
    for address, value in [('C16', '-101000.00'), ('C20', '-100970.00'),
                           ('C23', '-100000.00'), ('C39', '-100000.00')]:
        entries.append(_entry('利润表', address, value, check=True))

    cash_inputs = {
        'C5': '80000.00', 'C7': '4000.00',
        'C17': '1000.00', 'C20': '490000.00',
        'C29': '2000.00', 'C30': '8000.00', 'C38': '10.00',
        'C41': '50000.00',
    }
    cash_targets = {
        '经营': ['C9', 'C10', 'C11', 'C12'],
        '投资': ['C22', 'C23', 'C25'],
        '筹资': ['C33', 'C34', 'C35'],
    }
    for activity, refs in cash_refs.items():
        for ref, address in zip(refs, cash_targets[{'operating': '经营', 'investing': '投资', 'financing': '筹资'}[activity]]):
            row = next(row for row in mapper.rows[('cash_flow', 'main')]
                       if row['row'].subject_raw == ref.cell.row_subject)
            sign = mapper._template_sign_adjustment('cash_flow', 'main', row, ref)
            cash_inputs[address] = str(mapper.value(ref) * sign)
    for address, value in cash_inputs.items():
        write('现金流量表', address, value)
    for address, value in [('C8', '84000.00'), ('C13', '96000.00'),
                           ('C14', '-12000.00'), ('C21', '491000.00'),
                           ('C26', '480000.00'), ('C27', '11000.00'),
                           ('C32', '10000.00'), ('C36', '23000.00'),
                           ('C37', '-13000.00'), ('C40', '-13990.00'),
                           ('C42', '36010.00')]:
        entries.append(_entry('现金流量表', address, value, check=True))

    supplement_inputs = {
        'C44': '-100000.00', 'C48': '15000.00', 'C49': '20000.00',
        'C50': '1000.00', 'C51': '2000.00', 'C54': '100.00', 'C55': '50.00',
        'C56': '2500.00', 'C57': '1000.00', 'C58': '-970.00',
        'C59': '5320.00', 'C60': '25000.00', 'C61': '17000.00',
        'C64': '-12000.00', 'C71': '36010.00',
        'C72': str(mapper.value(opening_cash) * mapper._template_sign_adjustment(
            'cash_flow_supplement', 'cash_change',
            {'row': SimpleNamespace(subject_raw='减:现金的上年年末余额'),
             'subject': '现金的期初余额', 'context': ''}, opening_cash)),
        'C76': '-13990.00',
    }
    for address, value in supplement_inputs.items():
        write('现金流量表', address, value)

    output = tmp_path / 'negative_presentation_formula_check.xls'
    contents, _ = build_workbook(TEMPLATE, updates)
    output.write_bytes(contents)
    checked = validate_workbook(TEMPLATE, output,
        {'entries': entries, 'metadata': [], 'source_all_balanced': True, 'tolerance_yuan': '0.01'})
    assert checked['integrity_pass'], checked['errors']
    assert not checked['formula_mismatches']
    assert all(item['status'] == 'match' for item in checked['formula_comparisons'])
    assert all(item['status'] == 'match' for item in checked['supplement_checks'])
