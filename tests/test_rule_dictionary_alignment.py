import json
from pathlib import Path

from src.xls_adapter import normalize
from src.reconciler import Graph, _Builder, _normalize


ROOT = Path(__file__).resolve().parents[1]


def _cas_catalog(mapping):
    labels = set(mapping.get('aliases', {})) | set(mapping.get('aliases', {}).values())
    for rule in mapping.get('rules', []):
        for term in [*rule.get('terms', []), *rule.get('preferred_terms', [])]:
            labels.update(term.get('subjects', []))
    for rows in mapping.get('equity_rows', []):
        labels.update(rows.get('subjects', []))
    for names in mapping.get('equity_columns', {}).values():
        labels.update(names)
    labels.update(mapping.get('reference_totals', {}))
    for variants in mapping.get('reference_totals', {}).values():
        for variant in variants:
            labels.update(subject for term in variant for subject in term.get('subjects', []))
    for item in mapping.get('combined_items', []):
        labels.update(item.get('subjects', []))
        for component in item.get('components', []):
            labels.update(component.get('subjects', []))
    for tree in ('presentation_children', 'explicit_detail_children'):
        for kind_or_parent, groups in mapping.get(tree, {}).items():
            if isinstance(groups, dict):
                for parent, children in groups.items():
                    labels.add(parent)
                    labels.update(children)
            else:
                labels.add(kind_or_parent)
                labels.update(groups)
    return labels


def _resolve(label, aliases):
    label = normalize(label)
    visited = set()
    while label in aliases and label not in visited:
        visited.add(label)
        label = aliases[label]
    return label


def _accounting_labels(config):
    labels = set()
    for subject, aliases in config.get('subjects', {}).items():
        labels.update(aliases)
        if not aliases and any('\u4e00' <= char <= '\u9fff' for char in subject):
            labels.add(subject)
    return labels


def _registered_child_labels(config, cas_catalog, cas_aliases):
    subjects = config.get('subjects', {})
    mapped_parents = set()
    for parent, aliases in subjects.items():
        if any(_resolve(label, cas_aliases) in cas_catalog for label in [parent, *aliases]):
            mapped_parents.add(parent)

    children = set()
    for tree in ('detail_children', 'context_children'):
        for parent, names in config.get(tree, {}).items():
            if isinstance(names, dict):
                for name, children_for_parent in names.items():
                    if name not in mapped_parents and name not in cas_catalog:
                        continue
                    for child in children_for_parent:
                        children.update(subjects.get(child, [child]))
            elif parent in mapped_parents or parent in cas_catalog:
                for name in names:
                    children.update(subjects.get(name, [name]))
    return children


def _accounting_canonical(label, config):
    normalized = _normalize(label, config)
    for subject, aliases in config.get('subjects', {}).items():
        if normalized in {_normalize(value, config) for value in [subject, *aliases]}:
            return subject
    return normalized


def test_every_accounting_subject_alias_is_mapped_or_a_registered_reference():
    accounting = json.loads((ROOT / 'rules/accounting_rules.json').read_text())
    mapping = json.loads((ROOT / 'rules/cas_mapping.json').read_text())
    cas_aliases = {normalize(key): normalize(value) for key, value in mapping.get('aliases', {}).items()}
    catalog = {_resolve(label, cas_aliases) for label in _cas_catalog(mapping)}

    legal_non_amount_rows = {
        normalize(label)
        for subject, aliases in accounting.get('subjects', {}).items()
        if subject.endswith('_section')
        for label in aliases
    }
    legal_non_amount_rows.add(normalize('小计'))
    legal_reference_rows = {normalize(label) for label in mapping.get('reference_rows', [])}
    registered_children = {
        _resolve(label, cas_aliases)
        for label in _registered_child_labels(accounting, catalog, cas_aliases)
    }

    missing = sorted({label for label in _accounting_labels(accounting)
                      if _resolve(label, cas_aliases) not in catalog
                      and _resolve(label, cas_aliases) not in registered_children
                      and normalize(label) not in legal_non_amount_rows
                      and normalize(label) not in legal_reference_rows})
    assert not missing, 'CAS 映射缺少会计科目/别名：' + '、'.join(missing)


def test_equity_component_aliases_and_split_labels_resolve_in_cas_mapping():
    accounting = json.loads((ROOT / 'rules/accounting_rules.json').read_text())
    mapping = json.loads((ROOT / 'rules/cas_mapping.json').read_text())
    cas_aliases = {normalize(key): normalize(value) for key, value in mapping.get('aliases', {}).items()}
    catalog = {_resolve(label, cas_aliases) for label in _cas_catalog(mapping)}
    legal_references = {normalize(label) for label in mapping.get('reference_rows', [])}

    # Component keys and snake_case aliases are implementation identifiers,
    # not source account names. Check every human-readable alias instead.
    labels = set()
    for definition in accounting.get('equity_components', {}).values():
        labels.update(definition.get('aliases', []))
        labels.update(definition.get('split_aliases', []))
    source_labels = {
        normalize(label) for label in labels
        if any('\u4e00' <= char <= '\u9fff' for char in label)
    }
    missing = sorted(label for label in source_labels
                     if _resolve(label, cas_aliases) not in catalog
                     and label not in legal_references)
    assert not missing, '权益列科目别名未接入 CAS 词典：' + '、'.join(missing)


def test_required_equity_column_and_cash_flow_synonyms_are_shared():
    accounting = json.loads((ROOT / 'rules/accounting_rules.json').read_text())
    mapping = json.loads((ROOT / 'rules/cas_mapping.json').read_text())
    cas_aliases = {normalize(key): normalize(value) for key, value in mapping.get('aliases', {}).items()}
    catalog = {_resolve(label, cas_aliases) for label in _cas_catalog(mapping)}
    builder = _Builder(Graph(), accounting)
    mapper = type('MapperView', (), {'aliases': cas_aliases, 'canonical': lambda self, label: _resolve(label, self.aliases)})()

    required_pairs = {
        '购买商品、接收劳务支付的现金': '购买商品、接受劳务支付的现金',
        '所有者投入普通股': '所有者投入的普通股',
        '股东投入普通股': '股东投入的普通股',
        '其他权益工具持有者投入的资本': '其他权益工具持有者投入资本',
        '股份支付计入所有者权益金额': '股份支付计入所有者权益的金额',
        '股份支付计入股东权益金额': '股份支付计入所有者权益的金额',
        '取得投资收益所收到的现金': '取得投资收益收到的现金',
        '取得借款所收到的现金': '取得借款收到的现金',
        '偿还债务所支付的现金': '偿还债务支付的现金',
        '购建固定资产、无形资产和其他长期资产所支付的现金': '购建固定资产、无形资产和其他长期资产支付的现金',
        '处置固定资产、无形资产和其他长期资产所收回的现金净额': '处置固定资产、无形资产和其他长期资产收回的现金净额',
        '减:现金的上年年末余额': '减:现金的期初余额',
        '一、上年期末余额': '一、上年年末余额',
        '二、本年期初余额': '二、本年年初余额',
        '本年增减变动金额(减少以"-"号列示)': '本年增减变动金额(减少以"-"号填列)',
        '本期增减变动金额(减少以"-"号填列)': '本年增减变动金额(减少以"-"号填列)',
        '本年增减变动金额(减少"-"号填)': '本年增减变动金额(减少以"-"号填列)',
        '偿还债务所支付的现金': '偿还债务支付的现金',
        '购建固定资产、无形资产和其他长期资产所支付的现金': '购建固定资产、无形资产和其他长期资产支付的现金',
        '处置固定资产、无形资产和其他长期资产所收回的现金净额': '处置固定资产、无形资产和其他长期资产收回的现金净额',
        '收到的其他与经营活动有关的现金': '收到其他与经营活动有关的现金',
        '支付的其他与经营活动有关的现金': '支付其他与经营活动有关的现金',
        '收到的其他与投资活动有关的现金': '收到其他与投资活动有关的现金',
        '支付的其他与投资活动有关的现金': '支付其他与投资活动有关的现金',
        '收到的其他与筹资活动有关的现金': '收到其他与筹资活动有关的现金',
        '支付的其他与筹资活动有关的现金': '支付其他与筹资活动有关的现金',
        '上期期末余额': '上年年末余额',
        '年末现金和现金等价物余额': '期末现金及现金等价物余额',
        '期末现金和现金等价物余额': '期末现金及现金等价物余额',
        '现金及现金等价物期初余额': '期初现金及现金等价物余额',
        '营业费用': '销售费用',
    }
    for source, canonical in required_pairs.items():
        assert builder.subject(source) == builder.subject(canonical)
        assert mapper.canonical(source) == mapper.canonical(canonical)
        assert mapper.canonical(source) in catalog

    parent_subtotal_aliases = accounting['equity_components']['parent_subtotal']['aliases']
    for label in ('归属于母公司所有者权益', '归属于母公司股东权益'):
        assert _normalize(label, accounting) in {_normalize(alias, accounting) for alias in parent_subtotal_aliases}
        assert mapper.canonical(label) == mapper.canonical('归属于母公司所有者权益合计')
    assert '购买少数股东股权' in _accounting_labels(accounting)
    assert mapper.canonical('购买少数股东股权') == '购买少数股东股权'
    assert any('购买少数股东股权' in rule.get('subjects', [])
               and rule.get('context') == 'capital'
               for rule in mapping.get('equity_rows', []))
    assert '其他权益' in mapping['equity_columns']['E']
    equity_row_labels = {
        label
        for rule in mapping['equity_rows']
        for label in rule.get('subjects', [])
    }
    assert '所有者投入的普通股' in equity_row_labels
    assert '其他权益工具持有者投入资本' in equity_row_labels
    assert '股份支付计入所有者权益的金额' in equity_row_labels
    assert mapping['presentation_children']['income_statement']['营业收入'] == [
        '主营业务收入', '其他业务收入', '保险服务收入']
    assert mapping['presentation_children']['income_statement']['营业成本'] == [
        '主营业务成本', '其他业务成本']


def test_sequence_prefix_punctuation_is_normalized_consistently():
    accounting = json.loads((ROOT / 'rules/accounting_rules.json').read_text())
    builder = _Builder(Graph(), accounting)

    equivalent_labels = [
        ('1、所有者投入资本', '1.所有者投入资本'),
        ('（一）归属于母公司所有者的综合收益总额', '归属于母公司所有者的综合收益总额'),
    ]
    for source, canonical in equivalent_labels:
        assert _normalize(source, accounting) == _normalize(canonical, accounting)
        assert builder.subject(source) == builder.subject(canonical)
        assert normalize(source) == normalize(canonical)

    for source in ('(6)实收资本', '6)实收资本', '⑥实收资本'):
        assert _normalize(source, accounting) == '实收资本'
        assert builder.subject(source) == builder.subject('实收资本')
        assert normalize(source) == '实收资本'

    for subject in ('1年内到期的非流动负债', '一年内到期的可转换公司债券'):
        assert _normalize(subject, accounting) == subject
        assert builder.subject(subject) == subject
