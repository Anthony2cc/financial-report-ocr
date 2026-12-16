"""Printed totals and their listed details cannot count twice in the XLS."""
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.xls_adapter import AdapterError, Mapper, _cell_id, normalize


def mapper_for(values):
    mapper = Mapper.__new__(Mapper)
    mapper.config = json.loads(Path('rules/cas_mapping.json').read_text())
    mapper.aliases = {normalize(k): normalize(v) for k, v in mapper.config['aliases'].items()}
    mapper.used, mapper.diagnostics, mapper.entries = set(), [], []
    mapper.scope = 'standalone'
    key = ('balance_sheet', 'main')
    mapper.blocks = {key: object()}
    rows, amounts = [], {}
    for index, (subject, amount) in enumerate(values):
        ref = SimpleNamespace(fragment_id='balance', fragment_row_index=index,
                              cell=SimpleNamespace(column_identifier='current', missing_reason=None,
                                                   source=SimpleNamespace(table_column_index=2)))
        amounts[_cell_id(ref)] = Decimal(amount) if amount is not None else None
        row = SimpleNamespace(row_type='account', subject_raw=subject, cells={'current': ref})
        rows.append({'row': row, 'subject': normalize(subject), 'context': '', 'classification': 'current_liability'})
    mapper.rows = {key: rows}
    mapper.value = lambda ref, dimension='yuan': amounts[_cell_id(ref)]
    mapper.provenance = lambda ref, coefficient: {'cell_id': _cell_id(ref), 'coefficient': str(coefficient)}
    return mapper


@pytest.mark.parametrize('values,expected', [
    ([('应付职工薪酬', '125'), ('其中:应付工资', '70'), ('应付福利费', '50')], '125.00'),
    ([('应付工资', '70'), ('应付福利费', '50')], '120.00'),
    ([('应付职工薪酬', None), ('应付工资', '70'), ('应付福利费', '50')], '120.00'),
    ([('应付职工薪酬', '0'), ('应付工资', None), ('应付福利费', None)], '0.00'),
])
def test_staff_total_precedes_details_and_legacy_details_sum_only_when_needed(values, expected):
    mapper = mapper_for(values)
    mapper.map_rules()
    entry = next(e for e in mapper.entries if e['sheet'] == '资产负债表' and e['address'] == 'F11')
    assert entry['value'] == expected
    assert all(f'["balance",{index},"current"]' in mapper.used
               for index, (_, amount) in enumerate(values) if amount is not None)


def test_tax_alias_preserves_explicit_detail_without_double_counting():
    mapper = mapper_for([('应交税费', '105'), ('其中:应交税金', '100')])
    mapper.map_rules()
    entry = next(e for e in mapper.entries if e['sheet'] == '资产负债表' and e['address'] == 'F12')
    assert entry['value'] == '105.00'
    assert len(entry['sources']) == 1
    assert len(mapper.used) == 2
    assert mapper.diagnostics[0]['code'] == 'INCLUDED_IN_AGGREGATE'


@pytest.mark.parametrize('values', [
    [('应交税费', '105'), ('应交税金', '100')],
    [('其中:应交税金', '100'), ('应交税费', '105')],
    [('应交税费', '105'), ('其他应付款', '20'), ('其中:应交税金', '100')],
    [('应交税费', '105'), ('应交税费', '105')],
])
def test_unproved_duplicate_tax_rows_still_block(values):
    mapper = mapper_for(values)
    mapper.map_rules()
    blocking = [d for d in mapper.diagnostics if d['severity'] == 'blocking']
    assert blocking and blocking[0]['code'] == 'MAPPING_AMBIGUOUS'
    assert len(blocking[0]['suspect_cells']) == 2
    assert '请对照原 PDF' in blocking[0]['message']


def test_empty_tax_total_does_not_discard_populated_detail():
    mapper = mapper_for([('应交税费', None), ('其中:应交税金', '100')])
    mapper.map_rules()
    entry = next(e for e in mapper.entries if e['sheet'] == '资产负债表' and e['address'] == 'F12')
    assert entry['value'] == '100.00'


@pytest.mark.parametrize('mode', ['unknown_classification', 'other_fragment', 'other_column'])
def test_detail_inclusion_needs_confirmed_classification_and_original_column(mode):
    mapper = mapper_for([('应交税费', '105'), ('其中:应交税金', '100')])
    rows = mapper.rows[('balance_sheet', 'main')]
    if mode == 'unknown_classification':
        for row in rows:
            row['classification'] = None
    elif mode == 'other_fragment':
        rows[1]['row'].cells['current'].fragment_id = 'other'
    else:
        rows[1]['row'].cells['current'].cell.source.table_column_index = 4
    if mode == 'other_fragment':
        original_value = mapper.value
        # Keep amount lookup independent of the source-fragment boundary.
        mapper.value = lambda ref, dimension='yuan': Decimal('100') if ref.fragment_id == 'other' else original_value(ref)
    mapper.map_rules()
    blocking = [d for d in mapper.diagnostics if d['severity'] == 'blocking']
    assert blocking and blocking[0]['code'] == 'MAPPING_AMBIGUOUS'
    assert len(blocking[0]['suspect_cells']) == 2
    assert '请对照原 PDF' in blocking[0]['message']


def test_known_truncated_cash_label_maps_without_mutating_original_subject():
    mapper = mapper_for([('货币资', '123456.78')])
    mapper.map_rules()
    entry = next(e for e in mapper.entries if e['sheet'] == '资产负债表' and e['address'] == 'C5')
    assert entry['value'] == '123456.78'
    assert mapper.rows[('balance_sheet', 'main')][0]['row'].subject_raw == '货币资'
