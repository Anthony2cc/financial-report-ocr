"""Independent read-back validation of BIFF8 structure, inputs and live formulas."""
from __future__ import annotations

from decimal import Decimal
import struct

import olefile
import xlrd

from .biff8_writer import (SHEETS, METADATA_INPUTS, TEMPLATE_SHA256, calculate,
                          compatible_template, coordinates, double_bytes, formula_map,
                          formula_inputs, input_cells, records, sha256, workbook_stream)


def _other_streams(path):
    with olefile.OleFileIO(str(path)) as ole:
        return {tuple(name): ole.openstream(name).read() for name in ole.listdir()
                if name not in (['Workbook'], ['Book'])}


def _directory_metadata(path):
    with olefile.OleFileIO(str(path)) as ole:
        return [(entry.sid, entry.name, entry.entry_type, entry.clsid, entry.dwUserFlags,
                 entry.createTime, entry.modifyTime, entry.sid_left, entry.sid_right, entry.sid_child)
                for entry in ole.direntries if entry]


def _canonical_records(recs, mutable):
    """Remove only authorized values and relocatable offsets, preserve everything else."""
    out = []
    sst_continuation = False
    for rec in recs:
        k, d = rec.kind, rec.data
        if k == 0xfc or k == 0x3c and sst_continuation:
            sst_continuation = True
            continue
        sst_continuation = False
        if k in (0x85, 0x20b, 0xd7, 0xff, 0x1c1, 0xd, 0x5f):
            # Contents validated separately, with immutable fields retained here.
            if k == 0x85: out.append((rec.sheet, k, d[4:]))
            elif k == 0x20b: out.append((rec.sheet, k, d[:12]))
            elif k == 0xd7: out.append((rec.sheet, k, len(d)))
            continue
        if k == 6:
            out.append((rec.sheet, k, d[:6] + d[16:]))
        elif k == 0xbd:
            row, col = struct.unpack_from('<HH', d)
            last = struct.unpack_from('<H', d, len(d) - 2)[0]
            for c in range(col, last + 1):
                xf, rk = struct.unpack_from('<HI', d, 4 + (c - col) * 6)
                key = (rec.sheet, row, c)
                out.append((key, 'numeric', xf) if key in mutable else (key, 0x27e, struct.pack('<HI', xf, rk)))
        elif k == 0xbe:
            row, first = struct.unpack_from('<HH', d)
            last = struct.unpack_from('<H', d, len(d) - 2)[0]
            for col in range(first, last + 1):
                xf = struct.unpack_from('<H', d, 4 + (col - first) * 2)[0]
                key = (rec.sheet, row, col)
                out.append((key, 'numeric', xf) if key in mutable else (key, 0x201, struct.pack('<H', xf)))
        elif k in (0x201, 0x27e, 0x203, 0xfd):
            row, col, xf = struct.unpack_from('<HHH', d)
            key = (rec.sheet, row, col)
            if key in mutable:
                out.append((key, 'text' if key in METADATA_INPUTS else 'numeric', xf))
            else:
                out.append((key, k, d[4:]))
        else:
            out.append((rec.sheet, k, d))
    return out


def _validate_indexes(recs):
    by_offset = {r.offset: r for r in recs}
    errors = []
    for rec in recs:
        d = rec.data
        if rec.kind == 0x85:
            pointer = struct.unpack_from('<I', d)[0]
            if pointer not in by_offset or by_offset[pointer].kind != 0x809:
                errors.append('Invalid BOUNDSHEET pointer')
        elif rec.kind == 0x20b:
            for index in range(12, len(d), 4):
                pointer = struct.unpack_from('<I', d, index)[0]
                expected = 0x55 if index == 12 else 0xd7
                if pointer not in by_offset or by_offset[pointer].kind != expected or by_offset[pointer].sheet != rec.sheet:
                    errors.append('Invalid INDEX pointer')
        elif rec.kind == 0xd7:
            back = struct.unpack_from('<I', d)[0]
            if not back: continue
            row_offset = rec.offset - back
            if row_offset not in by_offset or by_offset[row_offset].kind != 0x208:
                errors.append('Invalid DBCELL row pointer')
                continue
            base = row_offset + len(by_offset[row_offset].data) + 4
            for index in range(4, len(d), 2):
                base += struct.unpack_from('<H', d, index)[0]
                if base not in by_offset or by_offset[base].kind not in (0x201,0x203,0x27e,0xbd,0xbe,0xfd,6,0x205):
                    errors.append('Invalid DBCELL cell pointer')
        elif rec.kind == 0xff:
            for index in range(2, len(d), 8):
                absolute, relative = struct.unpack_from('<IH', d, index)
                header = absolute - relative
                if header not in by_offset or by_offset[header].kind not in (0xfc, 0x3c):
                    errors.append('Invalid EXTSST pointer')
    return errors


def _comparison_tolerance(plan, entries):
    """Printed-source tolerance only; never used for written bytes or caches."""
    values = [entry.get('tolerance_yuan', plan.get('tolerance_yuan', '0.01')) for entry in entries]
    if not values:
        values = [plan.get('tolerance_yuan', '0.01')]
    tolerances = [Decimal(str(value)) for value in values]
    if any(not value.is_finite() or value < 0 for value in tolerances):
        raise ValueError('Source comparison tolerance_yuan must be finite and nonnegative')
    return max(tolerances)


def validate_workbook(template, output, plan):
    """Return separate integrity and financial-comparison states; never alter files."""
    errors, mismatches, comparisons, metadata_comparisons = [], [], [], []
    template_book = xlrd.open_workbook(str(template), formatting_info=True)
    book = xlrd.open_workbook(str(output), formatting_info=True)
    old_recs, new_recs = records(workbook_stream(template)[1]), records(workbook_stream(output)[1])
    original_formulas, formulas = formula_map(old_recs), formula_map(new_recs)
    compatible_template(template_book, old_recs)
    compatible_template(book, new_recs)
    allowed = input_cells(template_book, original_formulas, old_recs)
    warnings = ([] if sha256(template) == TEMPLATE_SHA256 else
                ['Template SHA256 differs from the reference; compatible structure was validated.'])
    mutable = set()
    for entry in plan['entries'] + plan['metadata']:
        if entry['status'] != 'write': continue
        key = (SHEETS.index(entry['sheet']), *coordinates(entry['address']))
        mutable.add(key)
        if key not in allowed | METADATA_INPUTS or key in original_formulas:
            errors.append('Forbidden planned write: ' + repr(key))
        actual = book.sheet_by_index(key[0]).cell_value(key[1], key[2])
        if key in METADATA_INPUTS:
            matches = (isinstance(entry['value'], str) and actual == entry['value']
                       and book.sheet_by_index(key[0]).cell_type(key[1], key[2]) == xlrd.XL_CELL_TEXT)
            metadata_comparisons.append({'sheet': entry['sheet'], 'address': entry['address'],
                                         'expected': entry['value'], 'actual': actual,
                                         'status': 'match' if matches else 'mismatch'})
            if not matches:
                errors.append('Metadata readback mismatch: ' + entry['sheet'] + '!' + entry['address'])
        else:
            expected = Decimal(entry['value'])
            if (book.sheet_by_index(key[0]).cell_type(key[1], key[2]) != xlrd.XL_CELL_NUMBER
                    or struct.pack('<d', actual) != double_bytes(expected)):
                errors.append('Amount readback mismatch: ' + entry['sheet'] + '!' + entry['address'])
    if set(formulas) != set(original_formulas):
        errors.append('Formula address set changed')
    for key in set(formulas) & set(original_formulas):
        old, new = original_formulas[key].data, formulas[key].data
        if old[:6] + old[16:] != new[:6] + new[16:]:
            errors.append('Formula AST/XF altered: ' + repr(key))
        if struct.unpack_from('<H', new, 14)[0] != (struct.unpack_from('<H', old, 14)[0] | 1):
            errors.append('Formula recalc flags incorrect: ' + repr(key))
    if _other_streams(template) != _other_streams(output):
        errors.append('Non-Workbook OLE streams changed')
    if _directory_metadata(template) != _directory_metadata(output):
        errors.append('OLE directory tree or metadata changed')
    if _canonical_records(old_recs, mutable) != _canonical_records(new_recs, mutable):
        errors.append('Unauthorized BIFF record changes')
    # Original SST records and all rich/extended string bytes remain an exact prefix;
    # only unique-count and appended text are allowed to differ.
    def sst_parts(recs):
        parts, started = [], False
        for rec in recs:
            if rec.kind == 0xfc: started = True; parts.append(rec.data)
            elif started and rec.kind == 0x3c: parts.append(rec.data)
            elif started: break
        return parts
    old_sst, new_sst = sst_parts(old_recs), sst_parts(new_recs)
    if len(new_sst) < len(old_sst): errors.append('SST lost records')
    else:
        for i, part in enumerate(old_sst):
            before, after = (part[:4] + part[8:], new_sst[i][:4] + new_sst[i][8:]) if i == 0 else (part, new_sst[i])
            if not after.startswith(before): errors.append('Original SST text/rich formatting changed')
    if template_book.sheet_names() != book.sheet_names(): errors.append('Sheet identities changed')
    for old, new in zip(template_book.sheets(), book.sheets()):
        if old.merged_cells != new.merged_cells: errors.append('Merged ranges changed')
        if (old.nrows, old.ncols) != (new.nrows, new.ncols): errors.append('Sheet dimensions changed')
    errors.extend(_validate_indexes(new_recs))
    if not any(r.kind == 0x1c1 and r.data == struct.pack('<HHI',449,0,0) for r in new_recs):
        errors.append('Missing RecalcId=0')
    if any(not any(r.kind == kind and r.data == b'\x01\x00' for r in new_recs)
           or any(r.kind == kind and r.data != b'\x01\x00' for r in new_recs) for kind in (0xd, 0x5f)):
        errors.append('Automatic recalculation disabled')
    cache_values = calculate(book, formulas)
    for key, expected in cache_values.items():
        sheet = book.sheet_by_index(key[0])
        if (sheet.cell_type(key[1], key[2]) != xlrd.XL_CELL_NUMBER
                or struct.pack('<d', sheet.cell_value(key[1], key[2])) != double_bytes(expected)):
            errors.append('Formula cache does not match its live formula: ' + repr(key))
    for entry in plan['entries']:
        if not entry.get('check_only'): continue
        key = (SHEETS.index(entry['sheet']), *coordinates(entry['address']))
        computed = cache_values.get(key)
        source = Decimal(entry['value']) if entry['value'] is not None else None
        diff = computed - source if source is not None and computed is not None else None
        tolerance = _comparison_tolerance(plan, [entry])
        if computed is None:
            errors.append('Missing formula at check_only target: ' + entry['sheet'] + '!' + entry['address'])
            status = 'missing_formula'
        else:
            status = 'match' if diff is not None and abs(diff) <= tolerance else 'source_difference' if diff is not None else 'not_disclosed'
        comparison = {'sheet': entry['sheet'], 'address': entry['address'], 'computed_yuan': str(computed),
                      'source_yuan': None if source is None else str(source),
                      'difference_yuan': None if diff is None else str(diff), 'tolerance_yuan': str(tolerance),
                      'status': status,
                      'source_cell_ids': [x['cell_id'] for x in entry['sources']]}
        dependencies = formula_inputs(formulas,key)
        comparison['contributing_source_cell_ids'] = sorted({source['cell_id'] for item in plan['entries']
                                                            if (SHEETS.index(item['sheet']),*coordinates(item['address'])) in dependencies
                                                            for source in item['sources']})
        comparisons.append(comparison)
        if comparison['status'] in ('source_difference', 'missing_formula'): mismatches.append(comparison)
    # The supplement contains static inputs, so independently verify its arithmetic
    # and its relationship to the main statement without fabricating any cells.
    supplement_checks = []
    cash_entries = [e for e in plan['entries'] if e['sheet'] == '现金流量表']
    written = {e['address'] for e in cash_entries if e['status'] == 'write'}
    cash = book.sheet_by_name('现金流量表')
    def amount(row):
        return Decimal(str(cash.cell_value(row - 1, 2)))
    def check(label, computed, target, rows):
        coordinates_used = {(SHEETS.index('现金流量表'), row - 1, 2) for row in rows}
        # Main-statement totals also inherit precision from the entries feeding
        # their formula, even when the source omitted the displayed subtotal.
        dependencies = set(coordinates_used)
        for key in coordinates_used:
            dependencies.update(formula_inputs(formulas, key))
        entries = [e for e in cash_entries if e['value'] is not None
                   and (SHEETS.index(e['sheet']), *coordinates(e['address'])) in dependencies]
        tolerance = _comparison_tolerance(plan, entries)
        difference = computed - target
        supplement_checks.append({'description': label, 'computed_yuan': str(computed),
                                   'target_yuan': str(target), 'difference_yuan': str(difference),
                                   'tolerance_yuan': str(tolerance),
                                   'source_cell_ids': sorted({source['cell_id'] for entry in entries for source in entry['sources']}),
                                   'status': 'match' if abs(difference) <= tolerance else 'source_difference'})
    if {'C44','C64'} <= written:
        check('间接法明细合计 = C64', amount(44) - amount(45) + sum((amount(r) for r in range(46,64)),Decimal(0)),
              amount(64), range(44, 65))
        check('补充资料C64 = 主表C14', amount(64), amount(14), (64, 14))
    if 'C76' in written:
        check('现金变动明细 = C76', amount(71)-amount(72)+amount(73)-amount(74)+amount(75), amount(76), range(71, 77))
        check('补充资料C76 = 主表C40', amount(76), amount(40), (76, 40))
    return {'schema_version': 'phase3.validation.v1', 'integrity_pass': not errors,
            'formula_count': len(formulas), 'formula_tokens_preserved': set(formulas) == set(original_formulas)
            and all(formulas[k].data[16:] == original_formulas[k].data[16:] for k in formulas),
            'errors': errors, 'warnings': warnings, 'formula_comparisons': comparisons, 'formula_mismatches': mismatches,
            'metadata_comparisons': metadata_comparisons,
            'supplement_checks': supplement_checks,
            'source_all_balanced': plan['source_all_balanced'], 'output_sha256': sha256(output),
            'recalc_policy': 'RecalcId.dwBuild=0; CalcMode=1; SaveRecalc=1; FORMULA.fAlwaysCalc=1',
            'excel_application_open_test': 'not_run',
            'limitations': ['按MS-XLS记录校验重算标记；未调用Microsoft Excel实际打开。',
                            '保全原模板的显示宽度和版式；未重排版。']}
