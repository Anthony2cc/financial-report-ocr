from decimal import Decimal
from pathlib import Path
import struct

import olefile
import pytest
import xlrd

from src.biff8_writer import (BiffError, METADATA_INPUTS, SHEETS, TEMPLATE_SHA256, address,
    build_workbook, compatible_template, formula_map, input_cells, records, sha256, workbook_stream)
from src.xls_validation import validate_workbook

TEMPLATE = Path(__file__).resolve().parents[1] / '报表模板.xls'
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason='Local BIFF8 template is not installed')


def patch_records(source, target, transform):
    name, stream = workbook_stream(source)
    patched = bytearray(stream)
    for rec in records(stream):
        changed = transform(rec)
        if changed is not None:
            assert len(changed) == len(rec.data)
            patched[rec.offset + 4:rec.offset + 4 + len(rec.data)] = changed
    target.write_bytes(source.read_bytes())
    with olefile.OleFileIO(str(target), write_mode=True) as ole:
        ole.write_stream(name, bytes(patched))
    return target


def plan_for(updates):
    return {'entries': [{'sheet': SHEETS[s], 'address': address(r, c), 'status': 'write',
                         'value': str(value), 'sources': []} for (s, r, c), value in updates.items()],
            'metadata': [], 'source_all_balanced': True}


def test_compatible_template_hash_and_non_green_inputs_are_not_blockers(tmp_path):
    def recolour(rec):
        if rec.kind == 0x31:
            payload = bytearray(rec.data)
            struct.pack_into('<H', payload, 4, 8)  # all font colours black
            return bytes(payload)
    template = patch_records(TEMPLATE, tmp_path / 'restyled.xls', recolour)
    assert sha256(template) != TEMPLATE_SHA256
    updates = {(1, 4, 2): Decimal('12345.67')}
    data, audit = build_workbook(template, updates)
    output = tmp_path / 'out.xls'
    output.write_bytes(data)
    validation = validate_workbook(template, output, plan_for(updates))
    assert validation['integrity_pass'], validation['errors']
    assert validation['formula_tokens_preserved']
    assert audit['template_sha256'] == sha256(template)
    assert audit['reference_template_sha256'] == TEMPLATE_SHA256
    assert audit['warnings'] and validation['warnings']
    book = xlrd.open_workbook(str(output), formatting_info=True)
    cell = book.sheet_by_index(1)
    assert cell.cell_value(4, 2) == 12345.67
    assert book.font_list[book.xf_list[cell.cell_xf_index(4, 2)].font_index].colour_index == 8


def test_prior_compatible_output_can_be_used_as_template(tmp_path):
    first, _ = build_workbook(TEMPLATE, {(1, 4, 2): Decimal('10')})
    template = tmp_path / 'first.xls'
    template.write_bytes(first)
    updates = {(1, 4, 2): Decimal('20')}
    second, audit = build_workbook(template, updates)
    output = tmp_path / 'second.xls'
    output.write_bytes(second)
    assert audit['warnings']
    assert validate_workbook(template, output, plan_for(updates))['integrity_pass']


def test_mulblank_and_subsequent_blank_slots_have_real_writable_records(tmp_path):
    updates = {(1, 1, 1): Decimal('12.34')}
    data, _ = build_workbook(TEMPLATE, updates)
    output = tmp_path / 'blank.xls'
    output.write_bytes(data)
    checked = validate_workbook(TEMPLATE, output, plan_for(updates))
    assert checked['integrity_pass'], checked['errors']
    assert xlrd.open_workbook(str(output)).sheet_by_index(1).cell_value(1, 1) == 12.34
    # Splitting MULBLANK creates BLANK records for the untouched neighbours.
    later = {(1, 1, 2): Decimal('23.45')}
    data, _ = build_workbook(output, later)
    target = tmp_path / 'blank-again.xls'
    target.write_bytes(data)
    checked = validate_workbook(output, target, plan_for(later))
    assert checked['integrity_pass'], checked['errors']


def test_static_record_allowlist_ignores_style_but_excludes_formula_metadata_and_absent_slots():
    book = xlrd.open_workbook(str(TEMPLATE), formatting_info=True)
    recs = records(workbook_stream(TEMPLATE)[1])
    formulas = formula_map(recs)
    allowed = input_cells(book, formulas, recs)
    assert (1, 4, 2) in allowed
    assert (1, 1, 1) in allowed
    assert not allowed.intersection(formulas)
    assert not allowed.intersection(METADATA_INPUTS)
    assert (1, 60000, 2) not in allowed
    for key in [next(iter(formulas)), (1, 60000, 2)]:
        with pytest.raises(BiffError, match='WRITE_PROTECTED|FORMULA_PROTECTED'):
            build_workbook(TEMPLATE, {key: Decimal(1)})


def test_sheet_renaming_or_reordering_is_rejected_with_structural_error(tmp_path):
    def rename(rec):
        if rec.kind == 0x85 and rec.data[8:].decode('utf-16le') == SHEETS[0]:
            return rec.data[:8] + '表报基本信息'.encode('utf-16le')
    template = patch_records(TEMPLATE, tmp_path / 'renamed.xls', rename)
    with pytest.raises(BiffError, match='TEMPLATE_STRUCTURE.*six sheets'):
        build_workbook(template, {})
    class Reordered:
        def sheet_names(self):
            return list(reversed(SHEETS))
    with pytest.raises(BiffError, match='TEMPLATE_STRUCTURE'):
        compatible_template(Reordered(), records(workbook_stream(TEMPLATE)[1]))


def test_sheet_directory_record_order_must_agree():
    book = xlrd.open_workbook(str(TEMPLATE), formatting_info=True)
    recs = records(workbook_stream(TEMPLATE)[1])
    first, second = [rec for rec in recs if rec.kind == 0x85][:2]
    first.data, second.data = second.data[:4] + first.data[4:], first.data[:4] + second.data[4:]
    with pytest.raises(BiffError, match='record order disagree'):
        compatible_template(book, recs)


def test_unplanned_static_changes_still_fail_record_integrity_without_cell_style_loop(tmp_path, monkeypatch):
    updates = {(1, 4, 2): Decimal('123.45')}
    data, _ = build_workbook(TEMPLATE, updates)
    output = tmp_path / 'good.xls'
    output.write_bytes(data)
    def corrupt(rec):
        if rec.kind == 0x27e and (rec.sheet, *struct.unpack_from('<HH', rec.data)) == (1, 5, 2):
            return rec.data[:6] + struct.pack('<I', 402)  # valid integer RK 100
    bad = patch_records(output, tmp_path / 'bad.xls', corrupt)
    monkeypatch.setattr(xlrd.sheet.Sheet, 'cell_xf_index', lambda *args: pytest.fail('Per-cell XF loop returned'))
    checked = validate_workbook(TEMPLATE, bad, plan_for(updates))
    assert not checked['integrity_pass']
    assert 'Unauthorized BIFF record changes' in checked['errors']
