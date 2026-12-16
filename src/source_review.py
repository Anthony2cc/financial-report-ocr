"""Lightweight versioned user observations; no PDF rendering or fingerprint replay."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

from .user_overlay import read_overlay


def apply_source_review(graph, report_path, registration, review_path=None):
    ledger = read_overlay(review_path)
    facts, cells = [], dict(graph.cells)
    for original in ledger.get('facts', []):
        fact = deepcopy(original)
        cell = cells.get(fact['cell_id'])
        if cell is None:
            continue  # A comparison/supplement may be outside the active graph.
        value = cell.value if 'value_source_unit' in fact else (
            Decimal(str(fact['permitted_effective_value_yuan'])) if fact.get('permitted_effective_value_yuan') is not None else None)
        cleared = fact.get('value_source_unit') == ''
        fact.update(permitted_effective_value_yuan=str(value) if value is not None else '0',
                    observed_value_yuan=None if cleared else str(value) if value is not None else None,
                    fact_type='observed_blank_or_dash' if cleared else 'observed_number',
                    classification='confirmed_ocr_error')
        metadata = {**cell.metadata, 'source_review': fact, 'user_cleared': cleared}
        cells[cell.id] = replace(cell, metadata=metadata)
        facts.append(fact)
    return replace(graph, cells=cells), {
        'ledger_path': str(review_path) if review_path else None, 'facts': facts,
        'reference_discrepancies': [], 'metadata_overrides': ledger.get('metadata_overrides', []),
        'subject_overrides': deepcopy(ledger.get('subject_overrides', []))}


def apply_remaining_reviewed_corrections(graph, repairs, review):
    """Record human values separately from mathematical automatic repairs."""
    from .glyph_repair import RepairResult
    overlays, logs = dict(repairs.overrides), list(repairs.logs)
    for fact in review['facts']:
        cell = graph.cells[fact['cell_id']]
        cleared = cell.metadata.get('user_cleared', False)
        value = cell.value
        if value is not None:
            overlays[cell.id] = value
        elif cleared:
            overlays.pop(cell.id, None)
        logs.append({'cell_id': cell.id, 'repair_type': 'source_verified',
                     'original_raw_text': fact.get('original_raw_text', cell.raw_text),
                     'source_value_yuan': fact.get('original_value_yuan'),
                     'repaired_value_yuan': None if cleared or value is None else str(value),
                     'repaired_value': fact.get('value_source_unit', ''),
                     'unit_multiplier': str(cell.unit_multiplier) if cell.unit_multiplier else None,
                     'source': cell.source, 'review_basis': 'user_web_review',
                     'source_review': fact, 'cleared': cleared, 'rule_names': []})
    return RepairResult(overlays, logs, list(repairs.ambiguities), repairs.config_fingerprint)
