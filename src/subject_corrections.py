"""Evidence-based OCR subject corrections, never changes to source HTML or amounts.

A familiar word alone is not evidence. Corrections need a unique standard slot
between known neighbours, or an independently printed row in another scope
with the same neighbours. Legitimate named accounts and detail rows are kept.
"""
from difflib import SequenceMatcher
from functools import lru_cache
import json
from pathlib import Path
import re
import unicodedata
from .table_structure import clean_subject_variants


ROOT = Path(__file__).resolve().parents[1]


def row_id(fragment_id, index):
    return json.dumps([fragment_id, index], ensure_ascii=False, separators=(',', ':'))


def decode_row_id(identifier):
    try:
        parts = json.loads(identifier)
    except (TypeError, ValueError):
        raise ValueError('科目行标识无效') from None
    if (not isinstance(parts, list) or len(parts) != 2 or not isinstance(parts[0], str)
            or type(parts[1]) is not int or parts[1] < 0):
        raise ValueError('科目行标识无效')
    return parts


def subject_text(value):
    if not isinstance(value, str) or any(unicodedata.category(c).startswith('C')
                                         or unicodedata.category(c) in ('Zl', 'Zp') for c in value):
        raise ValueError('科目名称须为单行文字，不能包含控制字符')
    value = value.strip()
    if not value or len(value) > 200:
        raise ValueError('科目名称不能为空，且不得超过200个字符')
    return value


def _name(value):
    value = clean_subject_variants(value)
    value = re.sub(r'^(?:[△▲☆★*#＃]|[一二三四五六七八九十\d]+[、.．)]|\([一二三四五六七八九十\d]+\))+', '', value)
    value = re.sub(r'^(?:加:|减:)', '', value)
    value = re.sub(r'\([^)]*(?:填列|表示|列示|增加|减少)[^)]*\)', '', value)
    return re.sub(r'[、，,:：]', '', value)


@lru_cache(maxsize=16)
def _rules_cached(mtime_ns, size):
    config = json.loads((ROOT / 'rules/subject_sequences.json').read_text(encoding='utf-8'))
    mapping = json.loads((ROOT / 'rules/cas_mapping.json').read_text(encoding='utf-8'))
    canonical_display = {}
    for values in config['sequences'].values():
        for sequence in values:
            for item in sequence:
                canonical_display.setdefault(_name(item), item)
    for item in mapping.get('aliases', {}).values():
        canonical_display.setdefault(_name(item), item)
    sequences = {kind: [[_name(item) for item in seq] for seq in values]
                 for kind, values in config['sequences'].items()}
    aliases = {_name(key): _name(value) for key, value in mapping.get('aliases', {}).items()}
    known = {item for values in sequences.values() for seq in values for item in seq}
    def collect(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'subjects':
                    known.update(_name(item) for item in value)
                    for item in value:
                        canonical_display.setdefault(_name(item), item)
                elif isinstance(value, (dict, list)):
                    collect(value)
        elif isinstance(node, list):
            for item in node:
                collect(item)
    collect(mapping)
    known.update(aliases)
    known.update(aliases.values())
    confusions = {_name(target): {_name(item) for item in values}
                  for target, values in config['contextual_confusions'].items()}
    return sequences, aliases, known, confusions, canonical_display


def _rules():
    paths = (ROOT / 'rules/subject_sequences.json', ROOT / 'rules/cas_mapping.json')
    stat = tuple((path.stat().st_mtime_ns, path.stat().st_size) for path in paths)
    return _rules_cached(stat, sum(size for _, size in stat))


def repair_subjects(report):
    """Correct only unique, independently anchored candidates; idempotent."""
    from .md_parser import normalize_subject
    sequences, aliases, known, confusions, canonical_display = _rules()
    snapshots = []
    for fragment in report.statements:
        if fragment.kind.value not in sequences:
            continue
        # Ignore explicit subitems when aligning standard top-level slots.
        rows = [(index, row) for index, row in enumerate(fragment.rows)
                if not re.match(r'^[\s△▲☆★*#]*(?:其中|其巾|共中)[:：]?', row.subject_raw)]
        names = [aliases.get(_name(row.subject_raw), _name(row.subject_raw)) for _, row in rows]
        snapshots.append((fragment, rows, names))
    changes = []
    for fragment, rows, names in snapshots:
        for position, (index, row) in enumerate(rows):
            if row.row_type != 'account' or row.subject_reviewed or row.subject_correction:
                continue
            original = names[position]
            before = names[position - 1] if position else None
            after = names[position + 1] if position + 1 < len(names) else None
            if before is None or after is None:
                continue
            duplicate = original in (before, after)
            # A recognized, nonduplicate account is never renamed just to fit
            # a template; different forms legitimately omit and reorder rows.
            if original in known and not duplicate:
                continue
            candidates = {}
            def propose(target, reason):
                if target == original or target not in known:
                    return
                lexical = (original in confusions.get(target, set())
                           or SequenceMatcher(None, original, target).ratio() >= .72)
                if not lexical and not (duplicate and target not in names):
                    return
                candidates.setdefault(target, []).append(reason)
            for seq in sequences[fragment.kind.value]:
                for slot in range(1, len(seq) - 1):
                    if seq[slot - 1] == before and seq[slot + 1] == after:
                        target = seq[slot]
                        # A duplicate needs another downstream/upstream anchor
                        # to distinguish an OCR duplicate from a real repeated row.
                        if duplicate and not (
                            slot + 2 < len(seq) and position + 2 < len(names)
                            and seq[slot + 2] == names[position + 2]
                            or slot > 1 and position > 1 and seq[slot - 2] == names[position - 2]
                        ):
                            continue
                        propose(target, '标准表样相邻项目顺序：' + ' → '.join(seq[slot - 1:slot + 2]))
            peer_targets = set()
            for other, other_rows, other_names in snapshots:
                if other.scope == fragment.scope or other.kind != fragment.kind:
                    continue
                # Both source grids must agree on the actual flanking labels,
                # not just ordinal row number or a coincidentally equal amount.
                for other_pos in range(1, len(other_names) - 1):
                    if other_names[other_pos - 1] == before and other_names[other_pos + 1] == after:
                        other_row = other_rows[other_pos][1]
                        if other_row.row_type == 'account':
                            if other_names[other_pos] in known:
                                peer_targets.add(other_names[other_pos])
                            propose(other_names[other_pos], '同报告另一口径以相同前后科目互证：'
                                    + before + ' → ' + other_names[other_pos] + ' → ' + after)
            if len(peer_targets) > 1:
                continue
            if len(candidates) == 1 and (not peer_targets or set(candidates) == peer_targets):
                target, evidence = next(iter(candidates.items()))
                # Keep the standard printed name (punctuation included) when
                # available in a peer; structural markers on the OCR error are
                # deliberately not copied to the corrected subject.
                display = next((peer.subject_raw for other, peer_rows, peer_names in snapshots
                                if other.kind == fragment.kind and other.scope != fragment.scope
                                for (_, peer), name in zip(peer_rows, peer_names)
                                if name == target and peer.row_type == 'account'), canonical_display.get(target, target))
                changes.append((fragment, index, row, display, evidence))
    for fragment, index, row, display, evidence in changes:
        original = row.subject_raw
        row.subject_raw = display
        row.subject_normalized, row.special_markers = normalize_subject(display)
        row.subject_correction = {'original_subject': original, 'subject': display,
                                  'reason': '；'.join(dict.fromkeys(evidence))}
        for cell in row.cells:
            cell.row_subject = display
        warning = f'科目OCR自动纠错：{original} → {display}（{row.subject_correction["reason"]}）'
        if warning not in fragment.extraction_warnings:
            fragment.extraction_warnings.append(warning)
    return len(changes)
