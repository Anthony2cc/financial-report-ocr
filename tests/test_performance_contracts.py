from decimal import Decimal
from types import SimpleNamespace

import pytest

from src import phase3_input
from src.xls_adapter import Mapper, normalize, _normalize_text


def test_subject_index_retains_order_duplicates_context_and_classification():
    mapper = Mapper.__new__(Mapper)
    mapper.aliases = {'现金及现金等价物': '现金'}
    rows = []
    for subject, context, classification, row_type in [
        ('现金', 'opening', 'cash', 'account'),
        ('存款', 'closing', 'cash', 'account'),
        ('现金及现金等价物', 'closing', 'cash', 'account'),
        ('现金', 'closing', 'other', 'account'),
        ('现金', 'closing', 'cash', 'section'),
    ]:
        rows.append({'row': SimpleNamespace(row_type=row_type), 'subject': subject,
                     'context': context, 'classification': classification})
    mapper.rows = {('cash_flow', 'main'): rows}
    assert mapper.matches('cash_flow', 'main', {'subjects': ['存款', '现金及现金等价物', '现金']}) == rows[:4]
    assert mapper.matches('cash_flow', 'main', {'subjects': ['现金'], 'context': 'closing',
                                              'classification': 'cash'}) == [rows[2]]
    assert mapper.matches('cash_flow', 'cash_composition', {'subjects': ['现金']}) == []


def test_mapping_index_keeps_duplicate_populated_rows_ambiguous():
    mapper = Mapper.__new__(Mapper)
    mapper.aliases = {}
    mapper.config = {}
    mapper.scope = 'standalone'
    mapper.rows = {('cash_flow', 'main'): [
        {'row': SimpleNamespace(row_type='account', subject_raw='现金', cells={'current':
            SimpleNamespace(fragment_id='cash', fragment_row_index=i, cell=SimpleNamespace(
                column_identifier='current', source=SimpleNamespace(table_column_index=1)))}),
         'subject': '现金', 'context': '', 'classification': None} for i in range(2)]}
    mapper.value = lambda *args: Decimal(10)
    with pytest.raises(phase3_input.AdapterError, match='现金'):
        mapper.terms('cash_flow', 'main', [{'subjects': ['现金']}])


def test_normalization_cache_is_bounded_and_does_not_cache_mapping_aliases():
    _normalize_text.cache_clear()
    for i in range(8300):
        normalize(f'科目{i}')
    assert _normalize_text.cache_info().currsize <= 8192
    first, second = Mapper.__new__(Mapper), Mapper.__new__(Mapper)
    first.aliases, second.aliases = {'其它': '甲', '其他': '甲'}, {'其他': '乙'}
    assert first.canonical('其它') == '甲'
    assert second.canonical('其它') == '乙'
    assert normalize(['其它']) == normalize(str(['其它']))


def test_phase_three_does_not_replay_or_hash_evidence():
    import inspect
    source = inspect.getsource(phase3_input)
    assert 'evaluate_report(' not in source
    assert 'load_admitted_report(' not in source
    assert 'sha256(' not in source


def test_state_content_version_uses_stats_without_reading_json(tmp_path, monkeypatch):
    from webapp.views import detail_content_version
    from pathlib import Path
    phase = tmp_path/'phase1'
    phase.mkdir()
    (phase/'financial_report.json').write_text('{}')
    def forbidden(*args, **kwargs):
        raise AssertionError('state polling must not open artifact contents')
    monkeypatch.setattr(Path, 'open', forbidden)
    job = {'id': 'job', 'revision': 1, 'state': 'review', 'result': {'phase1': str(phase)}}
    assert detail_content_version(job, SimpleNamespace(data=tmp_path))
