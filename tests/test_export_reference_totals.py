import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.xls_adapter import Mapper, _cell_id, normalize


def mapper_for_reference(values, mapped_subjects):
    mapper = Mapper.__new__(Mapper)
    mapper.scope = 'standalone'
    mapper.config = json.loads(Path('rules/cas_mapping.json').read_text())
    mapper.aliases = {normalize(k): normalize(v) for k, v in mapper.config['aliases'].items()}
    mapper.used, mapper.diagnostics = set(), []
    rows, amounts, refs = [], {}, {}
    for index, (subject, amount) in enumerate(values.items()):
        ref = SimpleNamespace(fragment_id='income', fragment_row_index=index,
                              cell=SimpleNamespace(column_identifier='current', missing_reason='dash' if amount is None else None,
                                                   source=SimpleNamespace(table_column_index=1)))
        refs[subject] = ref
        amounts[_cell_id(ref)] = Decimal(amount) if amount is not None else None
        row = SimpleNamespace(row_type='account', subject_raw=subject, cells={'current': ref})
        rows.append({'row': row, 'subject': normalize(subject), 'context': '', 'classification': None})
        if subject in mapped_subjects:
            mapper.used.add(_cell_id(ref))
    mapper.rows = {('income_statement', 'main'): rows}
    mapper.value = lambda ref: amounts[_cell_id(ref)]
    mapper.provenance = lambda ref, coefficient: {'cell_id': _cell_id(ref), 'coefficient': str(coefficient)}
    return mapper, refs


def test_classification_subtotal_is_reference_only_when_both_identities_match():
    mapper, _ = mapper_for_reference({'净利润': '100', '(一)按经营持续性分类': '100',
                                     '持续经营净利润': '100', '终止经营净利润': None}, {'净利润'})
    mapper.unmapped()
    result = next(d for d in mapper.diagnostics if d['subject'] == '(一)按经营持续性分类')
    assert result['code'] == 'VERIFIED_TOTAL_REFERENCE'
    assert len(result['reference_checks']) == 2


@pytest.mark.parametrize('classification, continuing', [('101', '100'), ('100', '99')])
def test_nonmatching_classification_subtotal_remains_blocked(classification, continuing):
    mapper, _ = mapper_for_reference({'净利润': '100', '按经营持续性分类': classification,
                                     '持续经营净利润': continuing, '终止经营净利润': None}, {'净利润'})
    mapper.unmapped()
    result = next(d for d in mapper.diagnostics if d['subject'] == '按经营持续性分类')
    assert result['code'] == 'UNMAPPED_AMOUNT'
    assert result['severity'] == 'blocking'


def test_reference_cannot_hide_unmapped_or_unrecognized_amounts():
    mapper, _ = mapper_for_reference({'净利润': '100', '按经营持续性分类': '100',
                                     '持续经营净利润': '100', '终止经营净利润': None,
                                     '未知损益分类': '100'}, set())
    mapper.unmapped()
    assert next(d for d in mapper.diagnostics if d['subject'] == '按经营持续性分类')['severity'] == 'blocking'
    assert next(d for d in mapper.diagnostics if d['subject'] == '未知损益分类')['severity'] == 'blocking'


def test_shareholder_attribution_alias_keeps_two_arithmetic_checks():
    mapper, _ = mapper_for_reference({'综合收益总额': '100', '归属于少数股东的综合收益总额': '20',
                                     '归属于母公司股东的综合收益总额': '80',
                                     '归属于母公司所有者的净利润': '50',
                                     '归属母公司所有者的其他综合收益的税后净额': '30'}, {'综合收益总额'})
    mapper.unmapped()
    result = next(d for d in mapper.diagnostics if d['subject'] == '归属于母公司股东的综合收益总额')
    assert result['code'] == 'VERIFIED_TOTAL_REFERENCE'
    assert len(result['reference_checks']) == 2


def test_deferred_tax_caption_variants_map_to_cash_adjustment():
    mapper, _ = mapper_for_reference({}, set())
    assert mapper.canonical('递延所得税资产的减少(增加以“-”填列)') == mapper.canonical('递延所得税资产减少')
    assert mapper.canonical('递延所得税负债的增加(减少以“-”填列)') == mapper.canonical('递延所得税负债增加')
