import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.xls_adapter import AdapterError, Mapper, _cell_id, normalize


def mapper_for_supplement(values):
    mapper = Mapper.__new__(Mapper)
    mapper.config = json.loads(Path('rules/cas_mapping.json').read_text())
    mapper.aliases = {normalize(k): normalize(v) for k, v in mapper.config['aliases'].items()}
    mapper.used, mapper.diagnostics, mapper.entries = set(), [], []
    mapper.scope = 'standalone'
    key = ('cash_flow_supplement', 'indirect_reconciliation')
    mapper.blocks = {key: object()}
    rows, amounts = [], {}
    for index, (subject, amount) in enumerate(values):
        ref = SimpleNamespace(fragment_id='supplement', fragment_row_index=index,
                              cell=SimpleNamespace(column_identifier='current', missing_reason=None,
                                                   source=SimpleNamespace(table_column_index=1)))
        amounts[_cell_id(ref)] = Decimal(amount)
        row = SimpleNamespace(row_type='account', subject_raw=subject, cells={'current': ref})
        rows.append({'row': row, 'subject': normalize(subject), 'context': '', 'classification': None})
    mapper.rows = {key: rows}
    mapper.value = lambda ref, dimension='yuan': amounts[_cell_id(ref)]
    mapper.provenance = lambda ref, coefficient: {'cell_id': _cell_id(ref), 'coefficient': str(coefficient)}
    return mapper


@pytest.mark.parametrize('caption', ['使用权资产摊销', '使用权资产折旧'])
def test_standalone_lease_charge_joins_depreciation_once(caption):
    mapper = mapper_for_supplement([
        ('固定资产折旧、油气资产折耗、生产性生物资产折旧', '100'),
        (caption, '20'), ('无形资产摊销', '30'), ('长期待摊费用摊销', '40'),
    ])
    mapper.map_rules()
    entries = {e['address']: e for e in mapper.entries
               if e['sheet'] == '现金流量表' and e['address'] in ('C49', 'C50', 'C51')}
    assert {address: e['value'] for address, e in entries.items()} == {'C49': '120.00', 'C50': '30.00', 'C51': '40.00'}
    assert len(entries['C49']['sources']) == 2
    sources = [source['cell_id'] for e in entries.values() for source in e['sources']]
    assert len(sources) == len(set(sources)) == 4


def test_explicit_depreciation_aggregate_does_not_add_lease_detail_twice():
    mapper = mapper_for_supplement([
        ('固定资产折旧、油气资产折耗、生产性生物资产折旧及使用权资产折旧', '120'),
        ('使用权资产摊销', '20'),
    ])
    mapper.map_rules()
    entry = next(e for e in mapper.entries if e['sheet'] == '现金流量表' and e['address'] == 'C49')
    assert entry['value'] == '120.00'
    assert len(entry['sources']) == 1
    assert len(mapper.used) == 2
    assert mapper.diagnostics[0]['code'] == 'INCLUDED_IN_AGGREGATE'


def test_investment_property_depreciation_and_lease_detail_join_c49_once():
    mapper = mapper_for_supplement([
        ('固定资产折旧、投资性房地产折旧、油气资产折耗、生产性生物资产折旧', '10000.00'),
        ('使用权资产折旧', '25000.00'),
    ])
    mapper.map_rules()
    entry = next(e for e in mapper.entries if e['sheet'] == '现金流量表' and e['address'] == 'C49')
    assert entry['value'] == '35000.00'
    assert len(entry['sources']) == 2


def test_investment_property_combined_total_preferred_over_lease_child():
    mapper = mapper_for_supplement([
        ('固定资产折旧、投资性房地产折旧、油气资产折耗、生产性生物资产折旧及使用权资产折旧', '35000.00'),
        ('使用权资产折旧', '25000.00'),
    ])
    mapper.map_rules()
    entry = next(e for e in mapper.entries if e['sheet'] == '现金流量表' and e['address'] == 'C49')
    assert entry['value'] == '35000.00'
    assert len(entry['sources']) == 1
    assert any(item['code'] == 'INCLUDED_IN_AGGREGATE' for item in mapper.diagnostics)


def test_two_populated_lease_synonyms_require_review_instead_of_summing():
    mapper = mapper_for_supplement([('固定资产折旧', '100'), ('使用权资产摊销', '20'), ('使用权资产折旧', '20')])
    mapper.map_rules()
    blocking = [d for d in mapper.diagnostics if d['severity'] == 'blocking']
    assert blocking and blocking[0]['code'] == 'MAPPING_AMBIGUOUS'
    assert len(blocking[0]['suspect_cells']) == 2
    assert '现金流量表补充资料' in blocking[0]['message']
