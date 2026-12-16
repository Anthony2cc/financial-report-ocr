"""Surgical BIFF8/CFB editing. No Office process or workbook regeneration.

Only static input records, SST additions, formula caches/recalc flags and byte
offset indexes may change. Every other record/stream is copied verbatim.
Compatible six-sheet templates retain their own styles and formula bytes;
unsupported sheet layouts or record types fail closed.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import io
import math
from pathlib import Path
import re
import struct

import olefile
import xlrd

TEMPLATE_SHA256 = '5c5e35081233d02f29ee456dfec92c14bc1d0d057072809f73b24700497d0e65'
SHEETS = ('报表基本信息', '资产负债表', '利润表', '现金流量表', '所有者权益变动表', '财务指标')
# Only these static LABELSST cells may receive report-derived text.  Titles
# belong to every sheet, including financial indicators; the other controls
# are report cycle, exact period, scope, audit date and audit number.
METADATA_INPUTS = ({(sheet, 0, 0) for sheet in range(len(SHEETS))}
                   | {(0, 3, 1), (0, 4, 1), (0, 3, 3), (0, 5, 3), (0, 6, 3)})


class BiffError(ValueError):
    code = 'BIFF_INVALID'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def address(row, col):
    letters = ''
    col += 1
    while col:
        col, digit = divmod(col - 1, 26)
        letters = chr(65 + digit) + letters
    return letters + str(row + 1)


def coordinates(addr):
    match = re.fullmatch(r'([A-Z]+)([1-9][0-9]*)', addr)
    if not match:
        raise BiffError('Invalid cell address: ' + addr)
    col = 0
    for ch in match[1]:
        col = col * 26 + ord(ch) - 64
    return int(match[2]) - 1, col - 1


@dataclass
class Record:
    offset: int
    kind: int
    data: bytes
    sheet: int

    def pack(self):
        if len(self.data) > 8224:
            raise BiffError('Oversized BIFF8 record')
        return struct.pack('<HH', self.kind, len(self.data)) + self.data


def records(stream):
    result, pos, sheet = [], 0, -1
    while pos < len(stream):
        if pos + 4 > len(stream):
            raise BiffError('Truncated BIFF header')
        kind, length = struct.unpack_from('<HH', stream, pos)
        data = stream[pos + 4:pos + 4 + length]
        if len(data) != length:
            raise BiffError('Truncated BIFF payload')
        if kind == 0x0809 and struct.unpack_from('<H', data, 2)[0] == 0x0010:
            sheet += 1
        result.append(Record(pos, kind, data, sheet))
        pos += 4 + length
    return result


def workbook_stream(path):
    with olefile.OleFileIO(str(path)) as ole:
        name = 'Workbook' if ole.exists('Workbook') else 'Book'
        return name, ole.openstream(name).read()


def formula_map(recs):
    out = {}
    for rec in recs:
        if rec.kind != 0x0006:
            continue
        if len(rec.data) < 22:
            raise BiffError('Short FORMULA')
        row, col, xf = struct.unpack_from('<HHH', rec.data)
        count = struct.unpack_from('<H', rec.data, 20)[0]
        if 22 + count > len(rec.data):
            raise BiffError('Truncated FORMULA tokens')
        key = (rec.sheet, row, col)
        if key in out:
            raise BiffError('Duplicate FORMULA address')
        out[key] = rec
    return out


def compatible_template(book, recs):
    """Mappings use fixed indices, so compatible names *and order* are required."""
    if tuple(book.sheet_names()) != SHEETS:
        raise BiffError('TEMPLATE_STRUCTURE: expected six sheets in the configured order')
    if book.biff_version != 80:
        raise BiffError('TEMPLATE_STRUCTURE: only BIFF8 workbooks are supported')
    worksheet_bofs = [r for r in recs if r.kind == 0x809 and len(r.data) >= 4
                      and struct.unpack_from('<H', r.data, 2)[0] == 0x10]
    if len(worksheet_bofs) != len(SHEETS):
        raise BiffError('TEMPLATE_STRUCTURE: expected six BIFF8 worksheets')
    # Record order, BOUNDSHEET order and xlrd's worksheet indices must agree;
    # otherwise a valid coordinate could be written into the wrong sheet.
    boundsheets = [r for r in recs if r.kind == 0x85]
    if len(boundsheets) != len(SHEETS) or any(
            len(bound.data) < 8 or struct.unpack_from('<I', bound.data)[0] != bof.offset
            or bound.data[5] != 0 for bound, bof in zip(boundsheets, worksheet_bofs)):
        raise BiffError('TEMPLATE_STRUCTURE: sheet directory and record order disagree')


def static_cell_records(recs):
    """Physical records this writer can update, rejecting duplicate cell slots."""
    cells = {}
    for rec in recs:
        if rec.sheet < 0:
            continue
        if rec.kind in (0x201, 0x203, 0x27e, 0xfd):
            minimum = {0x201: 6, 0x203: 14, 0x27e: 10, 0xfd: 10}[rec.kind]
            if len(rec.data) != minimum:
                raise BiffError('Malformed static cell record')
            row, col = struct.unpack_from('<HH', rec.data)
            keys = [(rec.sheet, row, col)]
        elif rec.kind in (0xbd, 0xbe):
            if len(rec.data) < 6:
                raise BiffError('Short multiple-cell record')
            row, first = struct.unpack_from('<HH', rec.data)
            last = struct.unpack_from('<H', rec.data, len(rec.data) - 2)[0]
            width = 6 if rec.kind == 0xbd else 2
            if first > last or len(rec.data) != 6 + (last - first + 1) * width:
                raise BiffError('Malformed multiple-cell record')
            keys = [(rec.sheet, row, col) for col in range(first, last + 1)]
        else:
            continue
        for key in keys:
            if key in cells:
                raise BiffError('Duplicate static cell address')
            cells[key] = rec.kind
    return cells


def input_cells(book, formulas, recs):
    """Existing non-formula numeric/blank slots, irrespective of font colour."""
    return {key for key, kind in static_cell_records(recs).items()
            if kind in (0x201, 0x203, 0x27e, 0xbd, 0xbe)
            and key not in formulas and key not in METADATA_INPUTS}


def evaluate_tokens(tokens, get_value):
    """Evaluate the admitted template's RPN directly, without eval or AST rewrite."""
    stack, pos = [], 0
    def scalar(value):
        if isinstance(value, list):
            raise BiffError('Unexpected range operand')
        return value
    while pos < len(tokens):
        token = tokens[pos]
        pos += 1
        if token in (0x24, 0x44, 0x64):
            row, col = struct.unpack_from('<HH', tokens, pos)
            stack.append(get_value(row, col & 0x3fff))
            pos += 4
        elif token in (0x25, 0x45, 0x65):
            r1, r2, c1, c2 = struct.unpack_from('<HHHH', tokens, pos)
            stack.append([get_value(r, c) for r in range(r1, r2 + 1)
                          for c in range(c1 & 0x3fff, (c2 & 0x3fff) + 1)])
            pos += 8
        elif token in (0x22, 0x42, 0x62):
            argc, fn = tokens[pos], struct.unpack_from('<H', tokens, pos + 1)[0]
            pos += 3
            if fn != 4 or not 0 < argc <= len(stack):
                raise BiffError('Unsupported template function')
            args = stack[-argc:]
            del stack[-argc:]
            stack.append(sum((sum(x, Decimal(0)) if isinstance(x, list) else x for x in args), Decimal(0)))
        elif token in (3, 4, 5, 6):
            rhs, lhs = scalar(stack.pop()), scalar(stack.pop())
            stack.append({3: lambda: lhs + rhs, 4: lambda: lhs - rhs,
                          5: lambda: lhs * rhs, 6: lambda: lhs / rhs}[token]())
        elif token == 0x15:
            pass
        elif token == 0x1e:
            stack.append(Decimal(struct.unpack_from('<H', tokens, pos)[0]))
            pos += 2
        elif token == 0x1f:
            stack.append(Decimal(str(struct.unpack_from('<d', tokens, pos)[0])))
            pos += 8
        else:
            raise BiffError(f'Unsupported formula token {token:#x}')
    if len(stack) != 1:
        raise BiffError('Invalid formula stack')
    return scalar(stack[0])


def calculate(book, formulas, updates=None):
    values, visiting = dict(updates or {}), set()
    def get(key):
        if key in values:
            return values[key]
        if key in visiting:
            raise BiffError('Circular formula')
        if key in formulas:
            visiting.add(key)
            d = formulas[key].data
            values[key] = evaluate_tokens(d[22:22 + struct.unpack_from('<H', d, 20)[0]],
                                         lambda r, c: get((key[0], r, c)))
            visiting.remove(key)
        else:
            sheet = book.sheet_by_index(key[0])
            values[key] = (Decimal(str(sheet.cell_value(key[1], key[2])))
                           if sheet.cell_type(key[1], key[2]) == xlrd.XL_CELL_NUMBER else Decimal(0))
        return values[key]
    return {key: get(key) for key in formulas}


def formula_inputs(formulas, key):
    """Resolve the original RPN's transitive static cell dependencies."""
    leaves, active = set(), set()
    def visit(cell):
        if cell not in formulas:
            leaves.add(cell)
        else:
            if cell in active: raise BiffError('Circular formula')
            active.add(cell)
            d=formulas[cell].data
            def read(row,col):
                visit((cell[0],row,col))
                return Decimal(0)
            evaluate_tokens(d[22:22+struct.unpack_from('<H',d,20)[0]],read)
            active.remove(cell)
    visit(key)
    return leaves


def double_bytes(value):
    value = Decimal(value)
    number = float(value)
    if not value.is_finite() or not math.isfinite(number):
        raise BiffError('Non-finite number')
    # Money is checked at cent resolution; finer EPS values use their own scale.
    quantum = Decimal(1).scaleb(min(-2, value.as_tuple().exponent))
    if Decimal(str(number)).quantize(quantum) != value.quantize(quantum):
        raise BiffError('Excel double cannot retain required precision: ' + str(value))
    return struct.pack('<d', number)


def _replace_cfb_stream(original, name, new_stream):
    """Grow the original regular-sector Workbook chain; leave other streams intact.

    Supports CFB v3 with header DIFAT (<=109 FAT sectors). No container rebuild,
    directory reorder, mini-stream rewrite, or macro-stream interpretation.
    """
    raw = bytearray(original)
    FREE, END, FAT = 0xffffffff, 0xfffffffe, 0xfffffffd
    with olefile.OleFileIO(io.BytesIO(original)) as ole:
        if ole.sectorsize != 512 or struct.unpack_from('<I', raw, 72)[0] != 0:
            raise BiffError('Unsupported CFB sector/DIFAT layout')
        entry = next(d for d in ole.direntries if d and d.name == name)
        if entry.size < 4096 or len(new_stream) < 4096:
            raise BiffError('Workbook must use regular CFB sectors')
        def chain(start):
            result = []
            while start != END:
                if start >= len(ole.fat) or start in result:
                    raise BiffError('Invalid CFB sector chain')
                result.append(start)
                start = int(ole.fat[start])
            return result
        workbook_chain = chain(entry.isectStart)
        directory_chain = chain(ole.first_dir_sector)
        fat_ids = [x for x in struct.unpack_from('<109I', raw, 76) if x != FREE]
        fat = []
        for sector in fat_ids:
            fat.extend(struct.unpack_from('<128I', raw, (sector + 1) * 512))
        def append_sector():
            sector = len(raw) // 512 - 1
            raw.extend(b'\x00' * 512)
            return sector
        needed = (len(new_stream) + 511) // 512
        while len(workbook_chain) < needed:
            workbook_chain.append(append_sector())
        while len(raw) // 512 - 1 > len(fat):
            if len(fat_ids) >= 109:
                raise BiffError('CFB DIFAT extension not supported')
            fat_ids.append(append_sector())
            fat.extend([FREE] * 128)
        for sector in fat_ids:
            fat[sector] = FAT
        for index, sector in enumerate(workbook_chain):
            fat[sector] = workbook_chain[index + 1] if index + 1 < needed else END if index + 1 == needed else FREE
            if index < needed:
                chunk = new_stream[index * 512:(index + 1) * 512]
                raw[(sector + 1) * 512:(sector + 2) * 512] = chunk.ljust(512, b'\x00')
        directory_pos = entry.sid * 128
        file_pos = (directory_chain[directory_pos // 512] + 1) * 512 + directory_pos % 512
        struct.pack_into('<Q', raw, file_pos + 120, len(new_stream))
        struct.pack_into('<I', raw, 44, len(fat_ids))
        struct.pack_into('<109I', raw, 76, *(fat_ids + [FREE] * (109 - len(fat_ids))))
        for i, sector in enumerate(fat_ids):
            struct.pack_into('<128I', raw, (sector + 1) * 512, *fat[i * 128:(i + 1) * 128])
    return bytes(raw)


def build_workbook(template, updates, texts=None):
    """Return (xls bytes, audit). Keys are (sheet_index, zero_based_row, col).

    Monetary values must already be rounded Decimal yuan. Text keys are the
    pinned static report-period/scope/title and audit fields in METADATA_INPUTS.
    Output publication is the caller's responsibility (use atomic replacement).
    """
    template = Path(template)
    template_hash = sha256(template)
    warnings = ([] if template_hash == TEMPLATE_SHA256 else
                ['Template SHA256 differs from the reference; compatible structure was validated.'])
    name, stream = workbook_stream(template)
    recs = records(stream)
    formulas = formula_map(recs)
    book = xlrd.open_workbook(str(template), formatting_info=True)
    compatible_template(book, recs)
    allowed = input_cells(book, formulas, recs)
    texts = dict(texts or {})
    updates = {key: Decimal(value) for key, value in updates.items()}
    if not set(updates) <= allowed or not set(texts) <= METADATA_INPUTS:
        raise BiffError('WRITE_PROTECTED: write outside static input allowlist')
    if (set(updates) | set(texts)) & set(formulas):
        raise BiffError('FORMULA_PROTECTED')
    if any(not isinstance(value, str) for value in texts.values()):
        raise BiffError('Metadata values must be text')
    caches = calculate(book, formulas, updates)
    changed, pending = {}, set(updates) | set(texts)
    sst = next(r for r in recs if r.kind == 0xfc)
    count, unique = struct.unpack_from('<II', sst.data)
    text_ids = {key: unique + i for i, key in enumerate(texts)}
    si = recs.index(sst)
    last_sst = si
    while last_sst + 1 < len(recs) and recs[last_sst + 1].kind == 0x3c:
        last_sst += 1
    tail = recs[last_sst]
    extra = bytearray()
    for value in texts.values():
        encoded = value.encode('utf-16le')
        units = len(encoded) // 2
        if units > 3000:
            raise BiffError('Metadata text exceeds admitted size')
        extra.extend(struct.pack('<HB', units, 1) + encoded)
    # Tail ends at a string boundary; start another CONTINUE if necessary.
    tail_data = tail.data + bytes(extra)
    tail_bytes = Record(0, tail.kind, tail_data, -1).pack() if len(tail_data) <= 8224 else tail.pack() + Record(0, 0x3c, bytes(extra), -1).pack()
    if texts:
        changed[tail.offset] = tail_bytes
        sst_bytes = bytearray(changed.get(sst.offset, sst.pack()))
        struct.pack_into('<II', sst_bytes, 4, count, unique + len(texts))
        changed[sst.offset] = bytes(sst_bytes)
    for rec in recs:
        d = rec.data
        if rec.kind in (0x201, 0x27e, 0x203, 0xfd):
            row, col, xf = struct.unpack_from('<HHH', d)
            key = (rec.sheet, row, col)
            if key in updates:
                changed[rec.offset] = Record(0, 0x203, d[:6] + double_bytes(updates[key]), rec.sheet).pack()
                pending.remove(key)
            elif key in texts:
                if rec.kind != 0xfd:
                    raise BiffError('Metadata cell is not LABELSST')
                changed[rec.offset] = Record(0, 0xfd, d[:6] + struct.pack('<I', text_ids[key]), rec.sheet).pack()
                pending.remove(key)
        elif rec.kind in (0xbd, 0xbe):
            row, first = struct.unpack_from('<HH', d)
            last = struct.unpack_from('<H', d, len(d) - 2)[0]
            keys = [(rec.sheet, row, col) for col in range(first, last + 1)]
            if not any(key in updates for key in keys):
                continue
            chunks = []
            width = 6 if rec.kind == 0xbd else 2
            for i, key in enumerate(keys):
                xf = struct.unpack_from('<H', d, 4 + i * width)[0]
                head = struct.pack('<HHH', row, key[2], xf)
                kind = 0x27e if rec.kind == 0xbd else 0x201
                payload = d[6 + i * width:4 + (i + 1) * width]
                if key in updates:
                    kind, payload = 0x203, double_bytes(updates[key])
                chunks.append(Record(0, kind, head + payload, rec.sheet).pack())
                pending.discard(key)
            changed[rec.offset] = b''.join(chunks)
        elif rec.kind == 6:
            row, col = struct.unpack_from('<HH', d)
            value = caches[rec.sheet, row, col]
            patched = bytearray(d)
            patched[6:14] = double_bytes(value)
            # MS-XLS fAlwaysCalc is bit 0; bit 1 is reserved and MUST stay zero.
            struct.pack_into('<H', patched, 14, struct.unpack_from('<H', d, 14)[0] | 1)
            changed[rec.offset] = Record(0, 6, bytes(patched), rec.sheet).pack()
        elif rec.kind == 0x1c1:
            changed[rec.offset] = Record(0, rec.kind, struct.pack('<HHI', 449, 0, 0), rec.sheet).pack()
        elif rec.kind in (0xd, 0x5f):
            changed[rec.offset] = Record(0, rec.kind, b'\x01\x00', rec.sheet).pack()
        elif rec.kind == 0xff:
            # A single bucket is sufficient (<65535 strings). Indexed SST contents
            # remain byte-identical; the bucket file offset is patched below.
            changed[rec.offset] = Record(0, 0xff, struct.pack('<HIHH', 65535, 0, 12, 0), -1).pack()
    if pending:
        raise BiffError('No writable record for ' + repr(pending))
    offsets, pos = {}, 0
    for rec in recs:
        offsets[rec.offset] = pos
        pos += len(changed.get(rec.offset, rec.pack()))
    offsets[len(stream)] = pos
    original_by_offset = {r.offset: r for r in recs}
    for rec in recs:
        d = bytearray(rec.data)
        if rec.kind == 0x85:
            struct.pack_into('<I', d, 0, offsets[struct.unpack_from('<I', d)[0]])
        elif rec.kind == 0x20b:
            # Some producer templates contain stale ibXF. Bind it to the actual
            # DefColWidth of this sheet, and relocate each DBCell pointer.
            colwidth = next(r for r in recs if r.sheet == rec.sheet and r.kind == 0x55)
            struct.pack_into('<I', d, 12, offsets[colwidth.offset])
            for index in range(16, len(d), 4):
                struct.pack_into('<I', d, index, offsets[struct.unpack_from('<I', rec.data, index)[0]])
        elif rec.kind == 0xd7:
            back = struct.unpack_from('<I', d)[0]
            if not back:
                continue
            first_row = rec.offset - back
            base = first_row + 4 + len(original_by_offset[first_row].data)
            struct.pack_into('<I', d, 0, offsets[rec.offset] - offsets[first_row])
            for index in range(4, len(d), 2):
                target = base + struct.unpack_from('<H', rec.data, index)[0]
                struct.pack_into('<H', d, index, offsets[target] - offsets[base])
                base = target
        elif rec.kind == 0xff:
            d = bytearray(struct.pack('<HIHH', 65535, offsets[sst.offset] + 12, 12, 0))
        else:
            continue
        changed[rec.offset] = Record(0, rec.kind, bytes(d), rec.sheet).pack()
    new_stream = b''.join(changed.get(rec.offset, rec.pack()) for rec in recs)
    output = _replace_cfb_stream(template.read_bytes(), name, new_stream)
    return output, {'template_sha256': template_hash, 'reference_template_sha256': TEMPLATE_SHA256,
                    'warnings': warnings, 'workbook_stream_before': len(stream),
                    'workbook_stream_after': len(new_stream), 'formula_count': len(formulas),
                    'numeric_write_count': len(updates), 'text_write_count': len(texts),
                    'formula_caches': {SHEETS[s] + '!' + address(r, c): str(v) for (s, r, c), v in caches.items()},
                    'changed_records': [{'original_offset': r.offset, 'kind': hex(r.kind),
                                         'new_offset': offsets[r.offset],
                                         'before_sha256': hashlib.sha256(r.pack()).hexdigest(),
                                         'after_sha256': hashlib.sha256(changed[r.offset]).hexdigest()}
                                        for r in recs if r.offset in changed and changed[r.offset] != r.pack()]}
