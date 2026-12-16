from decimal import Decimal
from pathlib import Path
import struct

import olefile
import pytest

from src.biff8_writer import SHEETS, address, build_workbook, records, workbook_stream
from src.xls_validation import validate_workbook

TEMPLATE = Path(__file__).resolve().parents[1] / '报表模板.xls'
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason='Local BIFF8 template is not installed')


def entry(sheet, addr, value, *, tolerance='0.01', check=False):
    return {'sheet': sheet, 'address': addr, 'value': str(value), 'sources': [],
            'status': 'check_formula' if check else 'write', 'check_only': check,
            'tolerance_yuan': tolerance}


def make_output(tmp_path, updates):
    contents, _ = build_workbook(TEMPLATE, updates)
    output = tmp_path / 'output.xls'
    output.write_bytes(contents)
    plan = {'entries': [entry(SHEETS[s], address(r, c), value) for (s, r, c), value in updates.items()],
            'metadata': [], 'source_all_balanced': True, 'tolerance_yuan': '0.01'}
    return output, plan


def test_check_only_uses_printed_precision_but_not_an_unrelated_entry(tmp_path):
    output, plan = make_output(tmp_path, {(3, 4, 2): Decimal('100000')})  # C5 -> C8 -> C14
    plan['entries'].append(entry('现金流量表', 'C14', '99950', tolerance='100', check=True))
    checked = validate_workbook(TEMPLATE, output, plan)
    assert checked['integrity_pass'], checked['errors']
    assert checked['formula_comparisons'][0]['status'] == 'match'
    assert checked['formula_comparisons'][0]['tolerance_yuan'] == '100'
    plan['entries'][-1]['tolerance_yuan'] = '49'
    plan['entries'][0]['tolerance_yuan'] = '10000'
    assert validate_workbook(TEMPLATE, output, plan)['formula_mismatches'][0]['status'] == 'source_difference'


def test_check_only_tolerance_fallback_is_plan_then_one_cent(tmp_path):
    output, plan = make_output(tmp_path, {})
    total = entry('现金流量表', 'C14', '.01', check=True)
    del total['tolerance_yuan']
    plan['entries'].append(total)
    assert not validate_workbook(TEMPLATE, output, plan)['formula_mismatches']
    total['value'] = '.02'
    assert validate_workbook(TEMPLATE, output, plan)['formula_mismatches']
    plan['tolerance_yuan'] = '1'
    assert not validate_workbook(TEMPLATE, output, plan)['formula_mismatches']


def test_supplement_uses_only_participating_entries_for_each_comparison(tmp_path):
    updates = {(3, 4, 2): Decimal('100'), (3, 43, 2): Decimal('100'), (3, 63, 2): Decimal('150')}
    output, plan = make_output(tmp_path, updates)
    for item in plan['entries']:
        if item['address'] == 'C44':
            item['tolerance_yuan'] = '100'
        if item['address'] == 'C5':
            item['tolerance_yuan'] = '25'
    checked = validate_workbook(TEMPLATE, output, plan)
    assert checked['integrity_pass'], checked['errors']
    internal, cross = checked['supplement_checks']
    assert internal['status'] == 'match' and internal['tolerance_yuan'] == '100'
    assert cross['status'] == 'source_difference' and cross['tolerance_yuan'] == '25'
    plan['entries'].append(entry('现金流量表', 'C14', '100', tolerance='100', check=True))
    cross = validate_workbook(TEMPLATE, output, plan)['supplement_checks'][1]
    assert cross['status'] == 'match' and cross['tolerance_yuan'] == '100'


def test_cash_change_comparisons_share_printed_tolerance_contract(tmp_path):
    updates = {(3, 70, 2): Decimal('100'), (3, 75, 2): Decimal('150'), (3, 4, 2): Decimal('100')}
    output, plan = make_output(tmp_path, updates)
    for item in plan['entries']:
        item['tolerance_yuan'] = '100'
    checked = validate_workbook(TEMPLATE, output, plan)
    assert checked['integrity_pass'], checked['errors']
    assert len(checked['supplement_checks']) == 2
    assert all(item['status'] == 'match' for item in checked['supplement_checks'])


def test_loose_source_tolerance_cannot_hide_even_tiny_write_readback_difference(tmp_path):
    output, plan = make_output(tmp_path, {(1, 4, 2): Decimal('100')})
    plan['entries'][0]['value'] = '100.001'
    plan['entries'][0]['tolerance_yuan'] = '10000'
    plan['tolerance_yuan'] = '10000'
    checked = validate_workbook(TEMPLATE, output, plan)
    assert not checked['integrity_pass']
    assert any('Amount readback mismatch' in error for error in checked['errors'])


def test_loose_source_tolerance_cannot_hide_even_tiny_formula_cache_difference(tmp_path):
    output, plan = make_output(tmp_path, {(3, 4, 2): Decimal('100')})
    name, stream = workbook_stream(output)
    changed = bytearray(stream)
    formula = next(rec for rec in records(stream) if rec.kind == 6 and rec.sheet == 3)
    current = struct.unpack_from('<d', formula.data, 6)[0]
    struct.pack_into('<d', changed, formula.offset + 10, current + .001)
    with olefile.OleFileIO(str(output), write_mode=True) as ole:
        ole.write_stream(name, bytes(changed))
    plan['tolerance_yuan'] = '10000'
    checked = validate_workbook(TEMPLATE, output, plan)
    assert not checked['integrity_pass']
    assert any('Formula cache does not match' in error for error in checked['errors'])


@pytest.mark.parametrize('value', ['-1', 'NaN', 'Infinity'])
def test_invalid_source_tolerance_is_rejected(tmp_path, value):
    output, plan = make_output(tmp_path, {})
    plan['entries'].append(entry('现金流量表', 'C14', '0', tolerance=value, check=True))
    with pytest.raises(ValueError, match='finite and nonnegative'):
        validate_workbook(TEMPLATE, output, plan)
