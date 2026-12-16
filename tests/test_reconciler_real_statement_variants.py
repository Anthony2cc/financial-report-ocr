from decimal import Decimal

import pytest

from src.diagnostics import generate_diagnostics
from src.reconciler import Cell, Graph, _Block, _Builder, evaluate, load_rules


def add_row(graph, builder, rows, label, amount, identifier, *, missing_reason=None):
    value = None if amount is None else Decimal(str(amount))
    graph.cells[identifier] = Cell(identifier, value, "" if amount is None else str(amount), Decimal(1),
                                   label, {}, {"missing_reason": missing_reason})
    rows.append({"key": builder.subject(label), "raw": label, "row_type": "account",
                 "row_id": identifier, "cells": {"current": identifier}})


def block(graph, builder, kind, rows, *, columns=None, scope="standalone", subtype="main"):
    return _Block(scope, kind, subtype, kind, "2025", "current", rows, columns or {}, kind)


def run_rules(blocks, wanted):
    config = load_rules()
    config["rules"] = [rule for rule in config["rules"] if rule["id"] in wanted]
    graph = Graph()
    builder = _Builder(graph, config)
    builder.blocks = blocks(graph, builder)
    builder.apply()
    return graph


def test_negative_deduction_sign_flips_only_when_it_balances_exactly():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("营业收入", "100", "revenue"),
            ("营业总成本", "-20", "cost_total"),
            ("营业利润", "80", "operating_profit"),
            ("利润总额", "70", "profit_total"),
            ("营业外收入", "0", "nonop_income"),
            ("减：营业外支出", "-10", "nonop_expenses"),
            ("所得税费用", "0", "tax"),
            ("净利润", "70", "net_profit"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "income_statement", rows)]

    graph = run_rules(statements, {"income.operating_profit", "income.profit_total", "income.net_profit"})
    results = {item["rule_id"]: item for item in evaluate(graph)}
    assert results["income.operating_profit"]["status"] == "balanced"
    assert results["income.profit_total"]["status"] == "balanced"
    assert results["income.net_profit"]["status"] == "balanced"
    assert graph.cells["cost_total"].value == Decimal("-20")
    assert next(e for e in graph.equations if e.rule_id == "income.operating_profit").metadata[
        "printed_negative_deduction_cells"] == ["cost_total"]
    assert next(e for e in graph.equations if e.rule_id == "income.profit_total").metadata[
        "printed_negative_deduction_cells"] == ["nonop_expenses"]


def test_negative_cash_outflow_and_cash_opening_match_algebraic_display():
    def statements(graph, builder):
        cash_rows = []
        for label, amount, identifier in [
            ("经营活动现金流入小计", "100", "inflow"),
            ("经营活动现金流出小计", "-30", "outflow"),
            ("经营活动产生的现金流量净额", "70", "operating_net"),
        ]:
            add_row(graph, builder, cash_rows, label, amount, identifier)
        supplement_rows = []
        for label, amount, identifier in [
            ("现金年末余额", "150", "ending"),
            ("减：现金年初余额", "-100", "opening"),
            ("现金及现金等价物净增加额", "50", "increase"),
        ]:
            add_row(graph, builder, supplement_rows, label, amount, identifier)
        return [block(graph, builder, "cash_flow", cash_rows),
                block(graph, builder, "cash_flow_supplement", supplement_rows,
                      subtype="cash_change")]

    graph = run_rules(statements, {"cash.operating_net", "supplement.cash_change"})
    assert all(result["status"] == "balanced" for result in evaluate(graph))
    assert {item.rule_id for item in graph.equations} == {"cash.operating_net", "supplement.cash_change"}
    assert next(e for e in graph.equations if e.rule_id == "cash.operating_net").metadata[
        "printed_negative_deduction_cells"] == ["outflow"]
    assert next(e for e in graph.equations if e.rule_id == "supplement.cash_change").metadata[
        "printed_negative_deduction_cells"] == ["opening"]


def test_negative_income_tax_benefit_is_not_flipped_when_formula_already_balances():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("利润总额", "100", "profit"),
            ("所得税费用", "-10", "tax"),
            ("净利润", "110", "net"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "income_statement", rows)]

    graph = run_rules(statements, {"income.net_profit"})
    assert evaluate(graph)[0]["status"] == "balanced"
    assert "printed_negative_deduction_cells" not in graph.equations[0].metadata


def test_finance_income_is_profit_addition_and_its_contiguous_interest_detail_is_not_double_counted():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("营业收入", "100", "revenue"),
            ("营业成本", "50", "cost"),
            ("财务收入", "5", "finance_income"),
            ("利息收入", "5", "interest_income"),
            ("营业利润", "55", "operating_profit"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "income_statement", rows)]

    graph = run_rules(statements, {"income.operating_profit"})
    assert not graph.skipped
    assert evaluate(graph)[0]["status"] == "balanced"
    assert set(graph.equations[0].coefficients) == {"revenue", "cost", "finance_income", "operating_profit"}


@pytest.mark.parametrize("label", [
    "信用减值损失转回", "信用减值转回", "资产减值损失转回", "资产减值转回",
    "信用减值损失转回/（计提）", "信用减值损失（计提）/转回",
])
@pytest.mark.parametrize("amount", [5, -5])
def test_loss_reversals_are_profit_additions(label, amount):
    def statements(graph, builder):
        rows = []
        for raw, row_amount, identifier in [
            ("营业收入", 100, "revenue"), ("营业成本", 50, "cost"),
            (label, amount, "loss_reversal"), ("营业利润", 50 + amount, "profit"),
        ]:
            add_row(graph, builder, rows, raw, row_amount, identifier)
        return [block(graph, builder, "income_statement", rows)]

    graph = run_rules(statements, {"income.operating_profit"})
    assert not graph.skipped
    assert evaluate(graph)[0]["status"] == "balanced"


def test_multiple_parenthesized_cost_lines_flip_as_one_confirmed_presentation():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("营业收入", "100", "revenue"),
            ("营业成本", "-30", "cost"),
            ("税金及附加", "-5", "taxes"),
            ("销售费用", "-10", "selling"),
            ("管理费用", "-15", "admin"),
            ("营业利润", "40", "profit"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "income_statement", rows)]

    graph = run_rules(statements, {"income.operating_profit"})
    assert not graph.skipped
    assert evaluate(graph)[0]["status"] == "balanced"
    assert graph.equations[0].metadata["printed_negative_deduction_cells"] == [
        "cost", "taxes", "selling", "admin"]


def test_cash_flow_without_inflow_subtotal_checks_outflow_details_and_net_from_receipts():
    def statements(graph, builder):
        rows = []
        values = [
            ("经营活动产生的现金流量", None, "section", "blank"),
            ("销售商品、提供劳务收到的现金", "100", "receipt", None),
            ("购买商品、接受劳务支付的现金", "-30", "goods", None),
            ("支付给职工以及为职工支付的现金", "-10", "staff", None),
            ("经营活动现金流出小计", "-40", "outflow", None),
            ("经营活动产生的现金流量净额", "60", "net", None),
        ]
        for label, amount, identifier, missing in values:
            add_row(graph, builder, rows, label, amount, identifier, missing_reason=missing)
        return [block(graph, builder, "cash_flow", rows)]

    graph = run_rules(statements, {"cash.operating_inflow_details", "cash.operating_outflow_details",
                                   "cash.operating_net"})
    results = {item["rule_id"]: item for item in evaluate(graph)}
    assert results["cash.operating_outflow_details"]["status"] == "balanced"
    assert results["cash.operating_net"]["status"] == "balanced"
    assert any(item["rule_id"] == "cash.operating_inflow_details"
               and item["status"] == "not_applicable" for item in graph.skipped)
    assert not any(item["status"] == "blocked" for item in graph.skipped)


@pytest.mark.parametrize("outflow", [40, -40])
@pytest.mark.parametrize("subtotal", [None, "经营活动现金流入小计", "现金流入小计"])
def test_cash_flow_without_outflow_subtotal_stops_at_net_and_uses_payments(subtotal, outflow):
    def statements(graph, builder):
        rows = []
        values = [
            ("经营活动产生的现金流量", None, "section"),
            ("销售商品、提供劳务收到的现金", 100, "receipt"),
        ]
        if subtotal:
            values.append((subtotal, 100, "inflow"))
        values += [
            ("购买商品、接受劳务支付的现金", outflow * Decimal("0.75"), "goods"),
            ("支付给职工以及为职工支付的现金", outflow * Decimal("0.25"), "staff"),
            ("经营活动产生的现金流量净额", 60, "net"),
            ("投资活动产生的现金流量", None, "investing_section"),
            ("收回投资收到的现金", 200, "investing_receipt"),
        ]
        for label, amount, identifier in values:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "cash_flow", rows)]

    graph = run_rules(statements, {"cash.operating_inflow_details", "cash.operating_outflow_details",
                                   "cash.operating_net"})
    assert not any(item["status"] == "blocked" for item in graph.skipped)
    assert all(result["status"] == "balanced" for result in evaluate(graph))
    equation = next(item for item in graph.equations if item.rule_id == "cash.operating_net")
    assert set(equation.coefficients) == {"inflow" if subtotal else "receipt", "goods", "staff", "net"}


def test_missing_cash_subtotal_does_not_ignore_unknown_amount_direction():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("经营活动产生的现金流量", None, "section"),
            ("销售商品、提供劳务收到的现金", 100, "receipt"),
            ("特殊现金调节", 40, "unknown"),
            ("经营活动产生的现金流量净额", 60, "net"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "cash_flow", rows)]

    graph = run_rules(statements, {"cash.operating_net"})
    assert not graph.equations
    assert graph.skipped[0]["status"] == "blocked"
    assert "特殊现金调节" in graph.skipped[0]["reason"]


@pytest.mark.parametrize("change_row", [False, True])
def test_equity_rollforward_without_change_amount_checks_unchanged_balances(change_row):
    def statements(graph, builder):
        rows = []
        values = [("二、本年年初余额", 10, "opening")]
        if change_row:
            values.append(("三、本年增减变动金额", None, "change"))
        values.append(("四、本年年末余额", 10, "ending"))
        for label, amount, identifier in values:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "equity_changes", rows,
                      columns={"current": {"period_role": "current"}})]

    graph = run_rules(statements, {"equity.ending", "equity.change_details"})
    assert len(graph.equations) == 1
    assert evaluate(graph)[0]["status"] == "balanced"
    assert set(graph.equations[0].coefficients) == {"opening", "ending"}
    assert any(item["rule_id"] == "equity.change_details" and item["status"] == "not_applicable"
               for item in graph.skipped)


@pytest.mark.parametrize("with_change_row", [False, True])
def test_equity_rollforward_uses_category_rows_when_change_total_is_unprinted(with_change_row):
    def statements(graph, builder):
        rows = []
        values = [
            ("一、上年年末余额", "10", "previous", None),
            ("二、本年年初余额", "10", "opening", None),
            ("三、本年增减变动金额", None, "change", "blank"),
            ("（一）综合收益总额", "5", "comprehensive", None),
            ("1.净利润", "5", "net_profit", None),
            ("（二）所有者投入和减少资本", "3", "capital_change", None),
            ("1.所有者投入的普通股", "3", "capital_item", None),
            ("四、本年年末余额", "18", "ending", None),
        ]
        for label, amount, identifier, missing in values:
            if identifier == "change" and not with_change_row:
                continue
            add_row(graph, builder, rows, label, amount, identifier, missing_reason=missing)
            if identifier == "change":
                rows[-1]["row_type"] = "section"
        return [block(graph, builder, "equity_changes", rows,
                      columns={"current": {"period_role": "current"}})]

    graph = run_rules(statements, {"equity.ending", "equity.change_details"})
    assert len(graph.equations) == 1
    assert evaluate(graph)[0]["status"] == "balanced"
    assert any(item["rule_id"] == "equity.change_details" and item["status"] == "not_applicable"
               for item in graph.skipped)
    assert set(graph.equations[0].coefficients) == {"opening", "comprehensive", "capital_change", "ending"}


def test_missing_equity_total_falls_back_to_parent_and_minority_equity():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("负债合计", "30", "liabilities"),
            ("归属于母公司所有者权益合计", "60", "parent_equity"),
            ("少数股东权益", "10", "minority"),
            ("负债和所有者权益总计", "100", "liabilities_equity"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        add_row(graph, builder, rows, "所有者权益", None, "section", missing_reason="blank")
        return [block(graph, builder, "balance_sheet", rows)]

    graph = run_rules(statements, {"bs.equity_details", "bs.liabilities_equity"})
    assert len(graph.equations) == 1
    assert evaluate(graph)[0]["status"] == "balanced"
    assert any(item["rule_id"] == "bs.equity_details" and item["status"] == "not_applicable"
               for item in graph.skipped)
    assert not any(item["status"] == "blocked" for item in graph.skipped)


def test_equity_cross_checks_parent_subtotal_when_balance_sheet_omits_equity_total():
    def statements(graph, builder):
        balance_rows = []
        for label, amount, identifier in [
            ("实收资本", "10", "bs_capital"),
            ("归属于母公司所有者权益合计", "60", "bs_parent_equity"),
            ("少数股东权益", "10", "bs_minority_equity"),
        ]:
            add_row(graph, builder, balance_rows, label, amount, identifier)

        columns = {
            "capital": {"label": "2025 / 实收资本"},
            "parent": {"label": "2025 / 归属于母公司所有者权益"},
            "minority": {"label": "2025 / 少数股东权益"},
            "total": {"label": "2025 / 所有者权益合计"},
        }
        cells = {}
        for column, amount in [("capital", "10"), ("parent", "60"),
                               ("minority", "10"), ("total", "70")]:
            identifier = "equity_ending:" + column
            graph.cells[identifier] = Cell(identifier, Decimal(amount), amount, Decimal(1),
                                           "四、本年年末余额", {})
            cells[column] = identifier
        equity_rows = [{"key": builder.subject("四、本年年末余额"),
                        "raw": "四、本年年末余额", "row_type": "account",
                        "row_id": "equity_ending", "cells": cells}]
        return [
            block(graph, builder, "balance_sheet", balance_rows, scope="consolidated"),
            block(graph, builder, "equity_changes", equity_rows, columns=columns,
                  scope="consolidated"),
        ]

    graph = run_rules(statements, {"equity.balance_cross"})
    results = evaluate(graph)
    assert len(graph.equations) == 3
    assert {equation.metadata["component"] for equation in graph.equations} == {
        "capital", "parent_subtotal", "minority_equity"}
    assert all(result["status"] == "balanced" for result in results)
    assert not any(item["status"] == "blocked" for item in graph.skipped)


def test_unprinted_income_attribution_and_blank_comprehensive_section_are_not_applicable():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier, missing in [
            ("净利润", "100", "net", None),
            ("综合收益总额", None, "comprehensive", "dash"),
            ("其他综合收益的税后净额", None, "oci", "blank"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier, missing_reason=missing)
        return [block(graph, builder, "income_statement", rows, scope="consolidated")]

    graph = run_rules(statements, {"income.net_attribution", "income.comprehensive"})
    assert not graph.equations
    assert {item["rule_id"]: item["status"] for item in graph.skipped} == {
        "income.net_attribution": "not_applicable", "income.comprehensive": "not_applicable"}


def test_printed_zero_comprehensive_total_is_not_treated_as_a_blank_row():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier, missing in [
            ("净利润", "100", "net", None),
            ("综合收益总额", "0", "comprehensive", None),
            ("其他综合收益的税后净额", None, "oci", "dash"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier, missing_reason=missing)
        graph.cells["oci"].metadata["assumed_zero"] = True
        return [block(graph, builder, "income_statement", rows)]

    graph = run_rules(statements, {"income.comprehensive"})

    assert len(graph.equations) == 1
    assert evaluate(graph)[0]["status"] == "unbalanced"
    assert not any(item["rule_id"] == "income.comprehensive" for item in graph.skipped)


def test_consolidated_equity_profit_cross_uses_comprehensive_totals_when_oci_is_zero():
    def statements(graph, builder):
        income_rows = []
        for label, amount, identifier in [
            ("其他综合收益的税后净额", "0", "oci"),
            ("归属于母公司所有者的综合收益总额", "70", "parent_comprehensive"),
            ("归属于少数股东的综合收益总额", "30", "minority_comprehensive"),
            ("综合收益总额", "100", "comprehensive"),
        ]:
            add_row(graph, builder, income_rows, label, amount, identifier)
        labels = {
            "parent": "2025 / 未分配利润",
            "minority": "2025 / 少数股东权益",
            "total": "2025 / 所有者权益合计",
        }
        columns = {key: {"label": value} for key, value in labels.items()}
        for key, amount in [("parent", "70"), ("minority", "30"), ("total", "100")]:
            identifier = "equity_" + key
            graph.cells[identifier] = Cell(identifier, Decimal(amount), amount, Decimal(1),
                                           "（一）综合收益总额", {})
        equity_rows = [{"key": "comprehensive_income", "raw": "（一）综合收益总额",
                        "row_type": "account", "row_id": "comprehensive_row",
                        "cells": {key: "equity_" + key for key in labels}}]
        return [block(graph, builder, "income_statement", income_rows, scope="consolidated"),
                block(graph, builder, "equity_changes", equity_rows, columns=columns,
                      scope="consolidated")]

    graph = run_rules(statements, {"equity.profit_cross_consolidated"})
    assert len(graph.equations) == 3
    assert all(result["status"] == "balanced" for result in evaluate(graph))


def test_consolidated_equity_profit_cross_uses_net_profit_attribution_when_oci_is_blank():
    def statements(graph, builder):
        income_rows = []
        for label, amount, identifier, missing in [
            ("归属于母公司所有者的净利润", "-300000.00", "parent_profit", None),
            ("少数股东损益", "-200000.00", "minority_profit", None),
            ("净利润", "-500000.00", "net_profit", None),
            ("其他综合收益的税后净额", None, "oci", "blank"),
            ("综合收益总额", None, "comprehensive", "blank"),
        ]:
            add_row(graph, builder, income_rows, label, amount, identifier, missing_reason=missing)
            if identifier == "comprehensive":
                graph.cells[identifier].metadata["assumed_zero"] = True
        columns = {
            "parent": {"label": "2022 / 归属于母公司所有者权益 / 未分配利润"},
            "minority": {"label": "2022 / 少数股东权益"},
            "total": {"label": "2022 / 所有者权益合计"},
        }
        equity_cells = {}
        for column, amount in (("parent", "-300000.00"), ("minority", "-200000.00"),
                               ("total", "-500000.00")):
            identifier = "equity_" + column
            graph.cells[identifier] = Cell(identifier, Decimal(amount), amount, Decimal(1),
                                           "（一）综合收益总额", {})
            equity_cells[column] = identifier
        equity_rows = [{"key": "comprehensive_income", "raw": "（一）综合收益总额",
                        "row_type": "account", "row_id": "comprehensive_row",
                        "cells": equity_cells}]
        return [block(graph, builder, "income_statement", income_rows, scope="consolidated"),
                block(graph, builder, "equity_changes", equity_rows, columns=columns,
                      scope="consolidated")]

    graph = run_rules(statements, {"equity.profit_cross_consolidated"})
    assert len(graph.equations) == 3
    assert all(result["status"] == "balanced" for result in evaluate(graph))


def test_unparseable_oci_does_not_count_as_blank_for_comprehensive_fallback():
    def statements(graph, builder):
        income_rows = []
        for label, amount, identifier, missing in [
            ("其他综合收益的税后净额", None, "oci_bad", "unparseable"),
            ("归属于母公司所有者的综合收益总额", "70", "parent_comprehensive", None),
            ("归属于少数股东的综合收益总额", "30", "minority_comprehensive", None),
        ]:
            add_row(graph, builder, income_rows, label, amount, identifier, missing_reason=missing)
            if identifier == "oci_bad":
                graph.cells[identifier].raw_text = "1,126,425,889,68"
        columns = {
            "parent": {"label": "2025 / 未分配利润"},
            "minority": {"label": "2025 / 少数股东权益"},
        }
        equity_cells = {}
        for column, amount in (("parent", "70"), ("minority", "30")):
            identifier = "equity_" + column
            graph.cells[identifier] = Cell(identifier, Decimal(amount), amount, Decimal(1),
                                           "（一）综合收益总额", {})
            equity_cells[column] = identifier
        equity_rows = [{"key": "comprehensive_income", "raw": "（一）综合收益总额",
                        "row_type": "account", "row_id": "comprehensive_row",
                        "cells": equity_cells}]
        return [block(graph, builder, "income_statement", income_rows, scope="consolidated"),
                block(graph, builder, "equity_changes", equity_rows, columns=columns,
                      scope="consolidated")]

    graph = run_rules(statements, {"equity.profit_cross_consolidated"})
    assert not graph.equations
    skipped = [item for item in graph.skipped if item["rule_id"] == "equity.profit_cross_consolidated"]
    assert skipped and skipped[0]["status"] == "blocked"


def test_parent_equity_cross_uses_net_profit_when_comprehensive_rows_are_blank():
    def statements(graph, builder):
        income_rows = []
        for label, amount, identifier, missing in [
            ("净利润", "12", "net_profit", None),
            ("其他综合收益的税后净额", None, "oci", "dash"),
            ("综合收益总额", None, "comprehensive", "blank"),
        ]:
            add_row(graph, builder, income_rows, label, amount, identifier, missing_reason=missing)
        columns = {
            "retained": {"label": "2025 / 未分配利润"},
            "total": {"label": "2025 / 所有者权益合计"},
        }
        cells = {}
        for column, amount in (("retained", "12"), ("total", "12")):
            identifier = "equity_" + column
            graph.cells[identifier] = Cell(identifier, Decimal(amount), amount, Decimal(1),
                                           "（一）综合收益总额", {})
            cells[column] = identifier
        equity_rows = [{"key": "comprehensive_income", "raw": "（一）综合收益总额",
                        "row_type": "account", "row_id": "comprehensive_row", "cells": cells}]
        return [block(graph, builder, "income_statement", income_rows),
                block(graph, builder, "equity_changes", equity_rows, columns=columns)]

    graph = run_rules(statements, {"equity.profit_cross_parent"})
    assert len(graph.equations) == 2
    assert all(result["status"] == "balanced" for result in evaluate(graph))


def test_consolidated_equity_cross_uses_parent_comprehensive_when_total_is_blank():
    def statements(graph, builder):
        income_rows = []
        for label, amount, identifier, missing in [
            ("归属于母公司所有者的综合收益总额", "70", "parent_comprehensive", None),
            ("归属于少数股东的综合收益总额", None, "minority_comprehensive", "blank"),
            ("其他综合收益的税后净额", "0", "oci", None),
            ("综合收益总额", None, "comprehensive", "dash"),
        ]:
            add_row(graph, builder, income_rows, label, amount, identifier, missing_reason=missing)
        columns = {
            "retained": {"label": "2025 / 未分配利润"},
            "minority": {"label": "2025 / 少数股东权益"},
            "total": {"label": "2025 / 所有者权益合计"},
        }
        cells = {}
        for column, amount in (("retained", "70"), ("minority", "0"), ("total", "70")):
            identifier = "equity_" + column
            graph.cells[identifier] = Cell(identifier, Decimal(amount), amount, Decimal(1),
                                           "（一）综合收益总额", {})
            cells[column] = identifier
        equity_rows = [{"key": "comprehensive_income", "raw": "（一）综合收益总额",
                        "row_type": "account", "row_id": "comprehensive_row", "cells": cells}]
        return [block(graph, builder, "income_statement", income_rows, scope="consolidated"),
                block(graph, builder, "equity_changes", equity_rows, columns=columns,
                      scope="consolidated")]

    graph = run_rules(statements, {"equity.profit_cross_consolidated"})
    assert len(graph.equations) == 2
    assert {equation.metadata["component"] for equation in graph.equations} == {
        "retained_earnings", "equity_total"}
    assert all(result["status"] == "balanced" for result in evaluate(graph))


def test_blank_preprinted_equity_rows_are_ignored_by_matrix_hierarchy():
    def statements(graph, builder):
        columns = {"c1": {"label": "2025 / 实收资本"},
                   "c2": {"label": "2025 / 所有者权益合计"}}
        rows = []
        for label, values, identifier in [
            ("三、本年增减变动金额", ("0", "0"), "change"),
            ("（一）所有者投入和减少资本", ("0", "0"), "category"),
            ("储备基金", (None, None), "blank_reserve"),
            ("四、本年年末余额", ("100", "100"), "ending"),
        ]:
            cells = {}
            for column, value in zip(columns, values):
                cell_id = identifier + ":" + column
                graph.cells[cell_id] = Cell(cell_id, None if value is None else Decimal(value),
                                            "—" if value is None else value, Decimal(1), label, {},
                                            {"missing_reason": "dash" if value is None else None})
                cells[column] = cell_id
            rows.append({"key": builder.subject(label), "raw": label, "row_type": "account",
                         "row_id": identifier, "cells": cells})
        return [block(graph, builder, "equity_changes", rows, columns=columns)]

    graph = run_rules(statements, {"equity.change_details"})
    assert len(graph.equations) == 2
    assert all(result["status"] == "balanced" for result in evaluate(graph))
    assert not graph.skipped


def test_restricted_cash_rows_generate_opening_and_ending_reference_checks():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("加：期初货币资金余额", "120", "opening_funds"),
            ("减：期初使用受限制现金和现金等价物", "20", "opening_restricted"),
            ("期初现金和现金等价物", "100", "opening_cash"),
            ("期末货币资金余额", "150", "ending_funds"),
            ("减：期末使用受限制现金和现金等价物", "30", "ending_restricted"),
            ("期末现金和现金等价物", "120", "ending_cash"),
            ("现金及现金等价物净增加额", "20", "increase"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "cash_flow_supplement", rows, subtype="cash_change")]

    graph = run_rules(statements, {"supplement.cash_change"})
    checks = {equation.rule_id: result for equation, result in zip(graph.equations, evaluate(graph))}
    assert checks["supplement.restricted_cash.opening"]["status"] == "balanced"
    assert checks["supplement.restricted_cash.ending"]["status"] == "balanced"
    assert checks["supplement.cash_change"]["status"] == "balanced"
    cash_change = next(equation for equation in graph.equations if equation.rule_id == "supplement.cash_change")
    assert cash_change.coefficients == {"ending_cash": Decimal("1"), "opening_cash": Decimal("-1"),
                                        "increase": Decimal("-1")}
    assert cash_change.metadata["restricted_cash_adjusted_balances"] == {
        "opening": "opening_cash", "ending": "ending_cash"}


def test_restricted_cash_rows_do_not_change_main_cash_ending_and_explain_difference():
    def statements(graph, builder):
        rows = []
        for label, amount, identifier in [
            ("五、现金及现金等价物净增加额", "44.73100000", "increase"),
            ("加：期初货币资金余额", "25.00000000", "opening_funds"),
            ("减：期初使用受限制现金和现金等价物", "0", "opening_restricted"),
            ("期初现金和现金等价物", "25.00000000", "opening_cash"),
            ("期末货币资金余额", "69.73100000", "ending_funds"),
            ("减：期末使用受限制现金和现金等价物", "2.24000000", "ending_restricted"),
            ("六、期末现金及现金等价物余额", "67.49100000", "ending_cash"),
        ]:
            add_row(graph, builder, rows, label, amount, identifier)
        return [block(graph, builder, "cash_flow", rows)]

    graph = run_rules(statements, {"cash.ending"})
    results = evaluate(graph)
    cash_result = next(result for result in results if result["rule_id"] == "cash.ending")
    assert cash_result["status"] == "unbalanced"
    assert cash_result["diff_amount"] == Decimal("2.24000000")
    equation = next(equation for equation in graph.equations if equation.rule_id == "cash.ending")
    assert equation.coefficients == {
        "ending_cash": Decimal("-1"), "opening_cash": Decimal("1"), "increase": Decimal("1")}
    checks = {item["rule_id"]: item for item in results}
    assert checks["supplement.restricted_cash.opening"]["status"] == "balanced"
    assert checks["supplement.restricted_cash.ending"]["status"] == "balanced"

    diagnostic = next(item for item in generate_diagnostics(graph) if item["rule_id"] == "cash.ending")
    cause = diagnostic["probable_causes"][0]
    assert "相差 2.24 元，恰等于期末受限现金变动额" in cause
    assert "对应活动其他现金流出并同步更新小计与净增加额" in cause
    assert "点击重校验" in cause

    equation.metadata["review_reference_discrepancy"] = True
    reviewed_diagnostic = next(
        item for item in generate_diagnostics(graph) if item["rule_id"] == "cash.ending")
    assert "恰等于期末受限现金变动额" in reviewed_diagnostic["probable_causes"][0]

    equation.metadata["review_reference_discrepancy"] = False
    nonmatching_result = {**cash_result, "diff_amount": Decimal("2.26")}
    nonmatching_diagnostic = next(
        item for item in generate_diagnostics(graph, results=[nonmatching_result])
        if item["rule_id"] == "cash.ending")
    assert not any("期末受限现金变动额" in cause
                   for cause in nonmatching_diagnostic["probable_causes"])
