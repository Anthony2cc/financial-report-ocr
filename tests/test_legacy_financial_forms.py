from decimal import Decimal
from types import SimpleNamespace

from src import acceptance
from src.expectations import derive_expectations
from src.reconciler import Graph, _Block, _Builder, evaluate, load_rules


def _builder():
    graph = Graph()
    builder = _Builder(graph, load_rules('rules'))
    return graph, builder


def _block(builder, graph, kind, rows, *, identifier='legacy'):
    built_rows = []
    for index, (raw, value, row_type) in enumerate(rows):
        cell_id = f'{identifier}:{index}'
        subject = builder.subject(raw)
        graph.cells[cell_id] = SimpleNamespace(
            id=cell_id, value=None if value is None else Decimal(str(value)), raw_text=str(value or ''),
            unit_multiplier=Decimal('1'), subject=subject, source={}, metadata={}, original_value=None,
        )
        built_rows.append({
            'row_id': f'{identifier}:row:{index}', 'raw': raw, 'key': subject,
            'row_type': row_type, 'cells': {'current': cell_id},
        })
    return _Block('standalone', kind, 'main', identifier, '2025', 'current', built_rows,
                  {'current': {}}, identifier)


def test_audited_object_clause_sets_only_the_three_listed_primary_statements():
    config = {'individual_scope': True, 'main_pages': {'standalone': '4-6'}}
    audit = ('我们审计了某会计师事务所财务报表，包括2025年12月31日的资产负债表，'
             '2025年度的利润表、2025年现金流量表以及相关财务报表附注。')

    expectation = derive_expectations(config, audit)

    assert expectation['expectation_status'] == 'confirmed'
    assert expectation['expected_statement_keys'] == [
        'standalone/balance_sheet', 'standalone/income_statement', 'standalone/cash_flow',
    ]


def test_ambiguous_audit_clause_does_not_invent_four_required_statements():
    expectation = derive_expectations(
        {'individual_scope': True, 'main_pages': {'standalone': '4-6'}},
        '我们审计了某公司的财务报表。',
    )

    assert expectation['expected_statement_keys'] == []


def test_manual_group_candidates_do_not_require_unlisted_equity_statement(monkeypatch):
    for name, value in {
        'active_structure_diagnostics': lambda _: [],
        'logical_structure_blockers': lambda _: [],
        'validate_semantics': lambda _: [],
        'fragment_is_comparative': lambda report, table: False,
        'column_is_comparative': lambda report, table, column: False,
    }.items():
        monkeypatch.setattr(acceptance, name, value)

    tables = []
    for kind in ('balance_sheet', 'income_statement', 'cash_flow'):
        cell = SimpleNamespace(
            value=Decimal('1'), source=SimpleNamespace(original_pdf_page_no=1, sub_pdf_page_no=1),
            unit=SimpleNamespace(value='yuan'), column_identifier='current',
        )
        tables.append(SimpleNamespace(
            columns=[SimpleNamespace(identifier='current')],
            rows=[SimpleNamespace(cells=[cell], subject_normalized='金额')],
            scope=SimpleNamespace(value='standalone'), kind=SimpleNamespace(value=kind),
            extraction_warnings=[],
        ))
    report = SimpleNamespace(
        coverage=lambda: {'standalone': ['balance_sheet', 'income_statement', 'cash_flow']},
        statements=tables, diagnostics=[], structural_diagnostics=[],
        page_map={'1': 1}, logical_statements=[], expected_subtable_keys=[],
        basic_info=SimpleNamespace(audit_report_number='report', audit_date='2025-01-01'),
    )
    manifest = {
        'statements': [
            {'scope': 'standalone', 'kind': kind, 'source': 'manual_group'}
            for kind in ('balance_sheet', 'income_statement', 'cash_flow', 'equity_changes')
        ],
        'user_page_config': {'require_cash_flow_supplement': False},
    }
    expectations = {
        'expected_scopes': ['standalone'], 'expectation_status': 'confirmed',
        'expected_statement_keys': [
            'standalone/balance_sheet', 'standalone/income_statement', 'standalone/cash_flow',
        ],
    }

    result = acceptance.assess_report(report, manifest, expectations)

    assert result['phase1_structure_pass'] is True
    assert result['missing_tables'] == {'standalone': []}


def test_legacy_income_statement_aliases_reconcile_all_reported_subtotals():
    graph, builder = _builder()
    rows = [
        ('一、主营业务收入', '500000.00', 'account'),
        ('减:主营业务成本', '300000.00', 'account'),
        ('主营业务税金及附加', '10000.00', 'account'),
        ('二、主营业务利润', '190000.00', 'account'),
        ('加:其他业务利润', '5000.00', 'account'),
        ('管理费用', '45000.00', 'account'),
        ('财务费用', '1000.00', 'account'),
        ('三、营业利润', '149000.00', 'account'),
        ('营业外收入', '3000.00', 'account'),
        ('减:营业外支出', '2000.00', 'account'),
        ('四、利润总额', '150000.00', 'account'),
        ('减:所得税', '37500.00', 'account'),
        ('五、净利润', '112500.00', 'account'),
    ]
    block = _block(builder, graph, 'income_statement', rows)

    for rule_id in ('income.main_business_profit', 'income.operating_profit',
                    'income.profit_total', 'income.net_profit'):
        rule = next(rule for rule in builder.c['rules'] if rule['id'] == rule_id)
        builder.linear(rule, block)

    results = evaluate(graph)
    assert len(results) == 4
    assert all(result['status'] == 'balanced' for result in results)


def test_legacy_cash_flow_repeated_subtotals_are_resolved_inside_activity_sections():
    graph, builder = _builder()
    rows = [
        ('一、经营活动产生的现金流量', None, 'section'),
        ('销售商品收到的现金', '100', 'account'),
        ('现金流入小计', '100', 'account'),
        ('购买商品支付的现金', '80', 'account'),
        ('现金流出小计', '80', 'account'),
        ('经营活动产生的现金流量净额', '20', 'account'),
        ('二、投资活动产生的现金流量', None, 'section'),
        ('收回投资收到的现金', '30', 'account'),
        ('现金流入小计', '30', 'account'),
        ('投资支付的现金', '10', 'account'),
        ('现金流出小计', '10', 'account'),
        ('投资活动产生的现金流量净额', '20', 'account'),
        ('三、筹资活动产生的现金流量', None, 'section'),
        ('收到其他筹资现金', '5', 'account'),
        ('现金流入小计', '5', 'account'),
        ('偿还债务支付的现金', '2', 'account'),
        ('现金流出小计', '2', 'account'),
        ('筹资活动产生的现金流量净额', '3', 'account'),
        ('五、现金及现金等价物净增加额', '43', 'account'),
    ]
    block = _block(builder, graph, 'cash_flow', rows)

    rules = {rule['id']: rule for rule in builder.c['rules']}
    for rule_id in (
        'cash.operating_inflow_details', 'cash.operating_outflow_details', 'cash.operating_net',
        'cash.investing_inflow_details', 'cash.investing_outflow_details', 'cash.investing_net',
        'cash.financing_inflow_details', 'cash.financing_outflow_details', 'cash.financing_net',
        'cash.net_increase',
    ):
        rule = rules[rule_id]
        getattr(builder, rule['type'])(rule, block)

    results = evaluate(graph)
    assert len(results) == 10
    assert all(result['status'] == 'balanced' for result in results)


def test_legacy_balance_sheet_aggregates_all_noncurrent_asset_groups():
    graph, builder = _builder()
    rows = [
        ('流动资产合计', '100', 'account'),
        ('长期投资合计', '0', 'account'),
        ('固定资产合计', '40', 'account'),
        ('无形资产及其他资产合计', '5', 'account'),
        ('递延税款借项', '5', 'account'),
        ('资产总计', '150', 'account'),
    ]
    block = _block(builder, graph, 'balance_sheet', rows)
    rules = {rule['id']: rule for rule in builder.c['rules']}

    builder.linear(rules['bs.assets_total'], block)
    builder.section_sum(rules['bs.noncurrent_assets_details'], block)

    assert evaluate(graph)[0]['status'] == 'balanced'
    assert graph.skipped[0]['rule_id'] == 'bs.noncurrent_assets_details'
    assert graph.skipped[0]['status'] == 'not_applicable'
