from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
import xlrd

from src.biff8_writer import BiffError, SHEETS, address, build_workbook, coordinates
from src.xls_validation import validate_workbook


TEMPLATE = Path(__file__).resolve().parents[1] / "报表模板.xls"
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason="Registered local BIFF8 template is not installed")


def metadata_plan(texts, updates=None):
    return {
        "metadata": [{"sheet": SHEETS[s], "address": address(r, c), "value": text, "status": "write"}
                     for (s, r, c), text in texts.items()],
        "entries": [{"sheet": SHEETS[s], "address": address(r, c), "value": str(value), "status": "write"}
                    for (s, r, c), value in (updates or {}).items()],
        "source_all_balanced": True,
    }


@pytest.mark.parametrize("period,cycle,scope", [
    ("2022年", "年报", "单体报表"),
    ("2025年1-6月", "半年报", "合并报表"),
    ("2025年1-9月", "季报", "母公司报表"),
])
def test_actual_period_and_scope_replace_template_defaults_without_rebuilding(tmp_path, period, cycle, scope):
    texts = {(0, 0, 0): period, (0, 3, 1): cycle, (0, 4, 1): period, (0, 3, 3): scope,
             (0, 5, 3): "2026-03-02", (0, 6, 3): "测试审字[2026]001号"}
    texts.update({(index, 0, 0): f"{sheet}第[{period}]期" for index, sheet in enumerate(SHEETS) if index})
    updates = {(1, *coordinates("C5")): Decimal("12345.67")}
    data, audit = build_workbook(TEMPLATE, updates, texts)
    output = tmp_path / "period.xls"
    output.write_bytes(data)
    checked = validate_workbook(TEMPLATE, output, metadata_plan(texts, updates))
    assert checked["integrity_pass"], checked["errors"]
    assert checked["formula_tokens_preserved"]
    assert audit["text_write_count"] == len(texts)
    assert len(checked["metadata_comparisons"]) == len(texts)
    assert all(item["status"] == "match" for item in checked["metadata_comparisons"])
    book = xlrd.open_workbook(output)
    for (sheet, row, col), expected in texts.items():
        assert book.sheet_by_index(sheet).cell_value(row, col) == expected


def test_metadata_cannot_write_another_label_or_formula():
    with pytest.raises(BiffError, match="WRITE_PROTECTED"):
        build_workbook(TEMPLATE, {}, {(0, *coordinates("A2")): "Replaced report instructions"})
    with pytest.raises(BiffError, match="WRITE_PROTECTED"):
        build_workbook(TEMPLATE, {}, {(1, *coordinates("C17")): "2025"})
    with pytest.raises(BiffError, match="WRITE_PROTECTED"):
        build_workbook(TEMPLATE, {(0, 0, 0): Decimal(2022)})


def test_metadata_requires_text():
    with pytest.raises(BiffError, match="Metadata values must be text"):
        build_workbook(TEMPLATE, {}, {(0, 0, 0): 2022})


def test_validator_detects_wrong_period_and_unplanned_scope_change(tmp_path):
    texts = {(0, 0, 0): "2022年", (0, 3, 3): "单体报表"}
    data, _ = build_workbook(TEMPLATE, {}, texts)
    output = tmp_path / "period.xls"
    output.write_bytes(data)
    plan = metadata_plan(texts)
    wrong = deepcopy(plan)
    wrong["metadata"][0]["value"] = "2025年"
    checked = validate_workbook(TEMPLATE, output, wrong)
    assert not checked["integrity_pass"]
    assert any("Metadata readback mismatch" in value for value in checked["errors"])
    missing = deepcopy(plan)
    missing["metadata"] = missing["metadata"][:1]
    checked = validate_workbook(TEMPLATE, output, missing)
    assert not checked["integrity_pass"]
    assert "Unauthorized BIFF record changes" in checked["errors"]
