"""New captions preserve totals, source evidence and the old workbook's formulas."""
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.xls_adapter import AdapterError, Mapper, _cell_id, _rows, normalize


def make_mapper(values, kind='balance_sheet', subtype='main'):
    mapper = Mapper.__new__(Mapper)
    mapper.config = json.loads(Path('rules/cas_mapping.json').read_text())
    mapper.aliases = {normalize(k): normalize(v) for k, v in mapper.config['aliases'].items()}
    mapper.used, mapper.diagnostics, mapper.entries = set(), [], []
    mapper.scope = 'standalone'
    rows, amounts, refs = [], {}, {}
    for index, (subject, value) in enumerate(values):
        ref = SimpleNamespace(fragment_id='source', fragment_row_index=index,
            cell=SimpleNamespace(column_identifier='current', row_subject=subject, missing_reason=None,
                                 source=SimpleNamespace(table_column_index=2, table_row_index=index)))
        identity = _cell_id(ref)
        amounts[identity] = Decimal(str(value)) if value is not None else None
        refs[identity] = ref
        rows.append(SimpleNamespace(subject_raw=subject, row_type='section' if subject.endswith('：') else 'account',
                                    cells={'current': ref}))
    block = SimpleNamespace(rows=rows)
    mapper.blocks = {(kind, subtype): block}
    mapper.rows = {(kind, subtype): _rows(block, kind, mapper.aliases)}
    mapper.value = lambda ref, dimension='yuan': amounts[_cell_id(ref)]
    mapper.provenance = lambda ref, coefficient: {
        'cell_id': _cell_id(ref), 'coefficient': str(coefficient), 'subject_raw': ref.cell.row_subject,
        'effective_value_yuan': None if amounts[_cell_id(ref)] is None else str(amounts[_cell_id(ref)]),
    }
    return mapper


def mapped(mapper, address, sheet='资产负债表'):
    return next(item for item in mapper.entries if item['sheet'] == sheet and item['address'] == address)


def finish(mapper):
    mapper.map_rules()
    mapper.unmapped()
    return mapper


@pytest.mark.parametrize('kind,subtype,target', [
    ('balance_sheet', 'main', '其他流动资产/其他非流动资产/其他应付款'),
    ('income_statement', 'main', '对应标准损益科目'),
    ('cash_flow', 'main', '对应活动的“收到/支付其他与…活动有关的现金”'),
    ('cash_flow_supplement', 'indirect_reconciliation', '对应活动的“收到/支付其他与…活动有关的现金”'),
    ('cash_flow_supplement', 'cash_change', '对应活动的“收到/支付其他与…活动有关的现金”'),
    ('equity_changes', 'main', '修改为标准权益变动表行名称，再点击保存并重校验'),
])
def test_unmapped_guidance_matches_statement_kind(kind, subtype, target):
    mapper = finish(make_mapper([('待核对非标科目', '10')], kind, subtype))
    issue = next(item for item in mapper.diagnostics if item['code'] == 'UNMAPPED_AMOUNT')
    assert issue['severity'] == 'blocking'
    assert target in issue['message']
    if kind != 'balance_sheet':
        assert '其他流动资产' not in issue['message']
        assert '其他应付款' not in issue['message']
    if kind == 'equity_changes':
        assert '收到/支付其他与' not in issue['message']
    if kind == 'equity_changes':
        assert '并入' not in issue['message']
        assert '清空本行金额' not in issue['message']


@pytest.mark.parametrize('section,subject,target', [
    ('流动资产', '碳排放权资产', 'C17'),
    ('流动资产', '合同履约成本', 'C14'),
    ('非流动资产', '合同履约成本', 'C37'),
    ('流动资产', '合同取得成本', 'C17'),
    ('非流动资产', '合同取得成本', 'C37'),
    ('流动资产', '合同结算', 'C14'),
    ('非流动资产', '合同结算', 'C37'),
    ('非流动资产', '固定资产净额', 'C26'),
    ('流动负债', '合同结算', 'F10'),
    ('非流动负债', '合同结算', 'F30'),
    ('非流动负债', '合同负债', 'F30'),
    ('流动负债', '租赁负债', 'F17'),
    ('非流动负债', '租赁负债', 'F25'),
    ('流动资产', '一年内到期的长期应收款', 'C16'),
    ('流动资产', '消耗性生物资产', 'C14'),
    ('流动资产', '开发产品', 'C14'),
    ('流动资产', '待抵扣进项税额', 'C17'),
    ('流动资产', '融出资金', 'C17'),
    ('非流动资产', '融出资金', 'C23'),
    ('非流动资产', '存出保证金', 'C37'),
    ('流动负债', '应付短期融资款', 'F5'),
    ('非流动负债', '保户储金及投资款', 'F30'),
    ('流动资产', '数据资源存货', 'C14'),
    ('非流动资产', '数据资源无形资产', 'C32'),
    ('非流动资产', '数据资源开发支出', 'C33'),
])
def test_explicit_nature_and_source_classification_choose_target(section, subject, target):
    mapper = finish(make_mapper([(section + '：', None), (subject, '123.45')]))
    assert mapped(mapper, target)['value'] == '123.45'
    assert not [item for item in mapper.diagnostics if item['severity'] == 'blocking']
    writes = [entry for entry in mapper.entries if entry['status'] == 'write']
    assert len(writes) == 1  # The same source must not land in current AND noncurrent.


def test_fixed_asset_net_amount_maps_to_legacy_fixed_asset_input():
    mapper = finish(make_mapper([('非流动资产：', None), ('固定资产净额', '500000.00')]))
    assert mapped(mapper, 'C26')['value'] == '500000.00'
    assert not [item for item in mapper.diagnostics if item['severity'] == 'blocking']


@pytest.mark.parametrize('prefix', ['(1)', '（一）', '12)', '12、', '12'])
def test_numbered_accounts_map_without_unmapped_amounts(prefix):
    mapper = finish(make_mapper([('流动资产：', None), (prefix + '货币资金', '123.45')]))
    assert mapped(mapper, 'C5')['value'] == '123.45'
    assert not [item for item in mapper.diagnostics if item['severity'] == 'blocking']


@pytest.mark.parametrize('subject', ['未知专项资产', '应收工程款'])
def test_unmapped_amount_message_has_one_separator_before_source_evidence(subject):
    mapper = finish(make_mapper([(subject, '20')]))
    issue = next(item for item in mapper.diagnostics if item['code'] == 'UNMAPPED_AMOUNT')
    assert '。。' not in issue['message']
    assert '。；' not in issue['message']
    if subject in mapper.config['unmapped_hints']:
        assert mapper.config['unmapped_hints'][subject].rstrip('。') + '。涉及科目：' in issue['message']
    else:
        assert '再点击重校验。涉及科目：' in issue['message']


@pytest.mark.parametrize('subject', ['合同履约成本', '合同取得成本', '合同结算', '融出资金', '应收工程款', '数据资源', '未知专项资产'])
def test_ambiguous_nature_or_maturity_is_not_guessed_into_other(subject):
    mapper = finish(make_mapper([(subject, '20')]))
    assert any(item['code'] == 'UNMAPPED_AMOUNT' for item in mapper.diagnostics)
    assert not any(entry['status'] == 'write' for entry in mapper.entries)


@pytest.mark.parametrize('section,parent,child,target', [
    ('流动资产', '其他流动资产', '碳排放权资产', 'C17'),
    ('流动资产', '存货', '合同履约成本', 'C14'),
    ('非流动资产', '无形资产', '特许经营权', 'C32'),
    ('非流动资产', '其他非流动资产', '合同取得成本', 'C37'),
    ('流动负债', '一年内到期的非流动负债', '一年内到期的租赁负债', 'F17'),
])
def test_explicit_details_keep_total_and_standalone_fields_add(section, parent, child, target):
    total = finish(make_mapper([(section + '：', None), (parent, '100'), ('其中：' + child, '20')]))
    standalone = finish(make_mapper([(section + '：', None), (parent, '100'), (child, '20')]))
    assert mapped(total, target)['value'] == '100.00'
    assert mapped(standalone, target)['value'] == '120.00'
    assert any(item['code'] == 'INCLUDED_IN_AGGREGATE' for item in total.diagnostics)


def test_three_identical_data_resource_details_remain_with_their_own_parents():
    mapper = finish(make_mapper([('流动资产：', None), ('存货', '100'), ('其中：数据资源', '20'),
        ('非流动资产：', None), ('无形资产', '80'), ('其中：数据资源', '30'),
        ('开发支出', '50'), ('其中：数据资源', '10')]))
    assert [mapped(mapper, addr)['value'] for addr in ('C14','C32','C33')] == ['100.00','80.00','50.00']
    assert not [item for item in mapper.diagnostics if item['severity'] == 'blocking']


def test_nested_income_detail_is_reference_when_outer_revenue_total_is_mapped():
    """An outer template total may absorb two levels of income details."""
    mapper = finish(make_mapper([
        ('一、营业总收入', '100'),
        ('营业收入', '100'),
        ('其中：主营业务收入', '80'),
        ('其他业务收入', '20'),
    ], kind='income_statement'))
    assert mapped(mapper, 'C4', sheet='利润表')['value'] == '100.00'
    assert not any(item['code'] == 'UNMAPPED_AMOUNT'
                   and item.get('subject') == '其他业务收入'
                   for item in mapper.diagnostics)
    detail = next(item for item in mapper.diagnostics
                  if item.get('subject') == '其他业务收入')
    assert detail['code'] == 'DETAIL_OR_ATTRIBUTION_REFERENCE'


def test_inclusive_longterm_total_subtracts_only_its_disclosed_special_component():
    mapper = finish(make_mapper([('非流动负债：', None), ('长期应付款', '100'),
        ('其中：专项应付款', '20'), ('长期应付职工薪酬', '5')]))
    assert mapped(mapper, 'F25')['value'] == '80.00'
    assert mapped(mapper, 'F26')['value'] == '25.00'


@pytest.mark.parametrize('values,target,expected', [
    ([('应收票据及应收账款','100'),('其中：应收票据','30'),('应收款项融资','10')], 'C9', '70.00'),
    ([('应收账款及合同资产','100'),('其中：应收账款','60'),('存货','10')], 'C14', '50.00'),
    ([('应收票据及应收账款','100'),('其中：应收账款','60'),('应收款项融资','10')], 'C8', '50.00'),
])
def test_combined_item_uses_disclosed_source_component_not_existing_target_total(values, target, expected):
    mapper = finish(make_mapper([('流动资产：', None)] + values))
    entry = mapped(mapper, target)
    assert entry['value'] == expected
    assert entry['operation'] == 'combined_total_minus_disclosed_components'
    assert not [item for item in mapper.diagnostics if item['severity'] == 'blocking']


def test_combined_items_need_enough_values_and_check_full_split():
    mapper = finish(make_mapper([('流动资产：',None), ('应收账款及合同资产','100')]))
    assert any(item['code'] == 'COMBINED_ITEMS_UNSPLIT' for item in mapper.diagnostics)
    assert mapped(mapper,'C9')['value'] is None and mapped(mapper,'C14')['value'] is None
    mismatch = finish(make_mapper([('流动资产：',None), ('应收账款及合同资产','100'),
                                   ('其中：应收账款','80'), ('合同资产','30')]))
    issue = next(item for item in mismatch.diagnostics if item['code'] == 'MAPPING_AMBIGUOUS')
    assert issue['severity'] == 'blocking' and issue['suspect_cells']
    assert '分项金额与合计不一致' in issue['message']


def test_same_destination_combined_line_counts_once():
    mapper = finish(make_mapper([('流动资产：',None),('存货及合同资产','100'),
        ('其中：存货','70'),('合同资产','30')]))
    assert mapped(mapper,'C14')['value'] == '100.00'


@pytest.mark.parametrize('section,parent,child,address', [
    ('经营活动产生的现金流量','收到的税费返还','收到增值税留抵退税款','C6'),
    ('经营活动产生的现金流量','支付的各项税费','缴回增值税留抵退税款','C11'),
    ('筹资活动产生的现金流量','支付其他与筹资活动有关的现金','偿还租赁负债本金和利息支付的现金','C35'),
    ('筹资活动产生的现金流量','吸收投资收到的现金','子公司吸收少数股东投资收到的现金','C29'),
])
def test_cash_flow_new_fields_work_as_standalone_or_included_detail(section,parent,child,address):
    standalone=finish(make_mapper([(section+'：',None),(child,'20')],kind='cash_flow'))
    total=finish(make_mapper([(section+'：',None),(parent,'100'),('其中：'+child,'20')],kind='cash_flow'))
    assert mapped(standalone,address,'现金流量表')['value']=='20.00'
    assert mapped(total,address,'现金流量表')['value']=='100.00'


def test_lease_payment_keeps_original_operating_or_financing_section():
    mapper=finish(make_mapper([('经营活动产生的现金流量：',None),('支付租金','20'),
        ('筹资活动产生的现金流量：',None),('支付租金','30')],kind='cash_flow'))
    assert mapped(mapper,'C12','现金流量表')['value']=='20.00'
    assert mapped(mapper,'C35','现金流量表')['value']=='30.00'


def test_new_insurance_income_and_cost_net_keep_source_signs():
    mapper=finish(make_mapper([('营业总收入','100'),('保险服务收入','100'),
        ('保险服务费用','40'),('分出保费的分摊','10'),('摊回保险服务费用','5'),
        ('承保财务损失','8'),('分出再保险财务收益','2')],kind='income_statement'))
    assert mapped(mapper,'C4','利润表')['value']=='100.00'
    assert mapped(mapper,'C5','利润表')['value']=='51.00'
    assert not [item for item in mapper.diagnostics if item['severity']=='blocking']


@pytest.mark.parametrize('label,value,expected', [
    ('摊回保险服务费用','5','-5.00'), ('摊回保险服务费用','-5','5.00'),
    ('摊回保险服务费用（摊回以负号填列）','-5','-5.00'),
    ('分出再保险财务收益（收益以负号填列）','-5','-5.00'),
])
def test_recoveries_and_explicit_signed_captions(label,value,expected):
    mapper=finish(make_mapper([(label,value)],kind='income_statement'))
    assert mapped(mapper,'C5','利润表')['value']==expected


def test_independent_investment_derecognition_income_is_not_dropped():
    standalone=finish(make_mapper([('其他收益','1'),('以摊余成本计量的金融资产终止确认收益','20')],kind='income_statement'))
    included=finish(make_mapper([('投资收益','100'),('其中：以摊余成本计量的金融资产终止确认收益','20')],kind='income_statement'))
    assert mapped(standalone,'C12','利润表')['value']=='20.00'
    assert mapped(included,'C12','利润表')['value']=='100.00'


def test_equity_aliases_update_context_for_generic_other_row():
    mapper=make_mapper([('股东投入和减少资本','20'),('其他','2'),('股东权益内部结转','5'),('其他','1')],kind='equity_changes')
    assert [row['context'] for row in mapper.rows[('equity_changes','main')]] == ['capital','capital','internal','internal']


def test_depreciation_combined_and_split_disclosure_are_equivalent():
    one=finish(make_mapper([('固定资产折旧、油气资产折耗、生产性生物资产折旧','100'),
        ('其中：固定资产折旧','60'),('油气资产折耗','30'),('生产性生物资产折旧','10')],
        kind='cash_flow_supplement',subtype='indirect_reconciliation'))
    split=finish(make_mapper([('固定资产折旧','60'),('油气资产折耗','30'),('生产性生物资产折旧','10')],
        kind='cash_flow_supplement',subtype='indirect_reconciliation'))
    assert mapped(one,'C49','现金流量表')['value']==mapped(split,'C49','现金流量表')['value']=='100.00'


@pytest.mark.parametrize('kind,values', [
    ('balance_sheet', [
        ('流动资产：',None),('货币资金','40'),('存货','60'),('其中：数据资源','10'),
        ('其他流动资产','100'),('其中：碳排放权资产','20'),
        ('应收账款及合同资产','100'),('其中：应收账款','70'),('应收款项融资','5'),('流动资产合计','305'),
        ('非流动资产：',None),('无形资产','100'),('其中：数据资源','20'),('开发支出','50'),
        ('其中：数据资源','10'),('长期应收款','70'),('非流动资产合计','220'),('资产总计','525'),
        ('流动负债：',None),('短期借款','100'),('一年内到期的非流动负债','30'),
        ('其中：一年内到期的租赁负债','20'),('流动负债合计','130'),
        ('非流动负债：',None),('长期应付款','100'),('其中：专项应付款','20'),
        ('长期应付职工薪酬','5'),('合同负债','15'),('非流动负债合计','120'),('负债合计','250'),
        ('所有者权益：',None),('实收资本','275'),('所有者权益合计','275'),('负债和所有者权益总计','525'),
    ]),
    ('income_statement', [
        ('营业总收入','100'),('保险服务收入','100'),('营业总成本','51'),('保险服务费用','40'),
        ('分出保费的分摊','10'),('摊回保险服务费用','5'),('承保财务损失','8'),('分出再保险财务收益','2'),
        ('营业利润','49'),('利润总额','49'),('所得税费用','9'),('净利润','40'),
    ]),
])
def test_extended_mapping_survives_actual_biff8_write_and_formula_readback(tmp_path,kind,values):
    from src.biff8_writer import SHEETS, build_workbook, coordinates
    from src.xls_validation import validate_workbook

    mapper=finish(make_mapper(values,kind=kind))
    assert not [item for item in mapper.diagnostics if item['severity']=='blocking']
    updates={(SHEETS.index(e['sheet']),*coordinates(e['address'])):Decimal(e['value'])
             for e in mapper.entries if e['status']=='write'}
    contents,_=build_workbook('报表模板.xls',updates)
    workbook=tmp_path/'mapped.xls';workbook.write_bytes(contents)
    result=validate_workbook('报表模板.xls',workbook,
                            {'entries':mapper.entries,'metadata':[],'source_all_balanced':True})
    assert result['integrity_pass'],result['errors']
    assert result['formula_tokens_preserved']
    assert not result['formula_mismatches'],result['formula_mismatches']


@pytest.mark.parametrize('label,amount,expected', [
    ('承保财务损失','8','8.00'),
    ('承保财务损失（损失以负号填列）','-8','8.00'),
    ('承保财务损失（损失以负号填列）','8','-8.00'),
])
def test_insurance_finance_cost_respects_explicit_loss_sign(label,amount,expected):
    mapper=finish(make_mapper([(label,amount)],kind='income_statement'))
    assert mapped(mapper,'C5','利润表')['value']==expected


def test_independent_income_after_another_account_does_not_inherit_old_parent():
    mapper=finish(make_mapper([('投资收益','100'),('信用减值损失（损失以负号填列）','-5'),
        ('以摊余成本计量的金融资产终止确认收益','20')],kind='income_statement'))
    assert mapped(mapper,'C12','利润表')['value']=='120.00'
    mapper=finish(make_mapper([('财务费用','10'),('税金及附加','5'),('汇兑损失','3')],kind='income_statement'))
    assert mapped(mapper,'C15','利润表')['value']=='-3.00'
    included=finish(make_mapper([('财务费用','10'),('其中：汇兑损失','3')],kind='income_statement'))
    assert mapped(included,'C15','利润表')['value'] is None
    assert not [item for item in included.diagnostics if item['severity']=='blocking']


def test_nested_component_is_split_from_its_direct_parent():
    mapper=finish(make_mapper([('非流动资产：',None),('固定资产及在建工程','100'),
        ('其中：固定资产','70'),('其中：固定资产清理','5'),('在建工程','30')]))
    assert [mapped(mapper,addr)['value'] for addr in ['C26','C27','C29']]==['65.00','30.00','5.00']


def test_merged_and_caption_and_loss_display_variant():
    mapper=finish(make_mapper([('非流动资产：',None),('使用权资产和其他非流动资产','100')]))
    assert mapped(mapper,'C37')['value']=='100.00'
    mapper=finish(make_mapper([('投资损失（损失以负号列示）','-10')],kind='income_statement'))
    assert mapped(mapper,'C12','利润表')['value']=='-10.00'


def test_split_nested_detail_from_selected_same_target_ancestor_total():
    mapper=finish(make_mapper([('非流动负债：',None),('长期应付款及租赁负债','100'),
        ('其中：长期应付款','70'),('其中：专项应付款','5'),('租赁负债','30')]))
    assert mapped(mapper,'F25')['value']=='95.00'
    assert mapped(mapper,'F26')['value']=='5.00'
