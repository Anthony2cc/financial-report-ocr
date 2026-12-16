"""Statement row numbers are removed without changing maturity captions."""
import pytest

from src.xls_adapter import normalize


@pytest.mark.parametrize('prefix', [
    '一、', '二.', '十一．', '二十一、',
    '(一)', '（十一）', '(1)', '(7)', '（6）', '（12）', '(百)',
    '1.', '12．', '1、', '6)', '12)', '１２）', '①', '1', '12',
    '一、(1)', '（一）12)', '▲ １２、',
])
def test_row_number_prefixes_are_removed(prefix):
    assert normalize(prefix + ' 货币资金：') == '货币资金'


@pytest.mark.parametrize('subject', [
    '1年内到期的非流动资产', '12年内到期的非流动资产',
    '一年内到期的非流动资产', '一年内到期的非流动负债',
    '1年内到期的非流动负债', '一年内到期的长期应收款',
])
def test_maturity_numbers_are_preserved(subject):
    assert normalize(subject) == subject


@pytest.mark.parametrize('prefix', ['1.', '12)', '(1)', '一、'])
@pytest.mark.parametrize('subject', ['1年内到期的非流动资产', '一年内到期的非流动负债'])
def test_row_numbers_before_maturity_captions_preserve_the_maturity(prefix, subject):
    assert normalize(prefix + subject) == subject


def test_unpunctuated_row_number_before_chinese_maturity_is_removed():
    assert normalize('12一年内到期的非流动负债') == '一年内到期的非流动负债'


@pytest.mark.parametrize(('printed', 'expected'), [
    ('营业利润/(亏损)', '营业利润'),
    ('利润／（亏损）总额', '利润总额'),
    ('净利润/(亏损)', '净利润'),
    ('经营活动产生/(使用)的现金流量净额', '经营活动产生的现金流量净额'),
    ('信用减值(转回)/损失', '信用减值损失'),
    ('存货的减少/(增加)', '存货的减少'),
    ('递延所得税资产的增加—净额', '递延所得税资产的增加'),
    ('营业收入（附注七(一)）', '营业收入'),
    ('七收到其他与经营活动有关的现金(35)(e)', '收到其他与经营活动有关的现金'),
])
def test_auditor_paired_captions_and_note_references_are_cleaned(printed, expected):
    assert normalize(printed) == expected
