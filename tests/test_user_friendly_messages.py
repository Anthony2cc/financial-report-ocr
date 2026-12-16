from types import SimpleNamespace

from src import acceptance
from src.mineru_client import MinerUError
from webapp.service import _friendly_exception_message


def test_acceptance_translates_scope_and_statement_ids_to_plain_chinese():
    assert acceptance._friendly_statement_ref("consolidated/balance_sheet") == "合并口径 · 资产负债表"
    assert acceptance._friendly_statement_ref("parent:cash_flow_supplement") == "母公司口径 · 现金流量表补充资料"
    report = SimpleNamespace(
        coverage=lambda: {},
        statements=[],
        diagnostics=[],
        structural_diagnostics=[],
        logical_statements=[],
        expected_subtable_keys=[],
        page_map={},
        expected_scopes=[],
    )
    result = acceptance.assess_report(
        report,
        {"full_document": True},
        {
            "expected_scopes": ["consolidated"],
            "expected_statement_keys": ["consolidated/balance_sheet"],
            "expectation_status": "confirmed",
        },
    )
    messages = [item["message"] for item in result["structural_blockers"]]
    assert any("合并口径 · 资产负债表" in message for message in messages)
    assert not any("consolidated/balance_sheet" in message for message in messages)


def test_worker_never_exposes_python_exception_names_to_users():
    assert "MinerUError" not in _friendly_exception_message(MinerUError("ProxyError: reset"))
    assert "ProxyError" not in _friendly_exception_message(MinerUError("ProxyError: reset"))
    assert "识别服务" in _friendly_exception_message(MinerUError("ProxyError: reset"))
    assert "AttributeError" not in _friendly_exception_message(AttributeError("missing field"))
    assert "重新识别" in _friendly_exception_message(AttributeError("missing field"))
