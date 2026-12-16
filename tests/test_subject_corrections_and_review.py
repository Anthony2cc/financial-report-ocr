"""Subject OCR corrections need source-layout proof and remain reversible."""
import json
from decimal import Decimal
from html import escape
from pathlib import Path

import pytest

from src.md_parser import Block, _parse_table
from src.logical_tables import assemble_logical_tables
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.subject_corrections import repair_subjects, row_id
from src.user_overlay import apply_report_overlay, read_overlay
from webapp.review import ReviewRequest, build_review, validate_request
from webapp.views import _statement_table

ROOT = Path(__file__).resolve().parents[1]


def fragment(subjects, *, scope=Scope.CONSOLIDATED, kind=StatementKind.BALANCE_SHEET, number=1):
    html = '<table><tr><td>项目</td><td>期末余额</td><td>期初余额</td></tr>' + ''.join(
        '<tr><td>' + escape(subject) + '</td><td>10.25</td><td>9.50</td></tr>' for subject in subjects) + '</table>'
    f = _parse_table(Block('', SourceLocation(original_pdf_page_no=3), html), kind, scope,
                     '资产负债表', AmountUnit.YUAN, '元', number)
    return f


@pytest.mark.parametrize('subjects,expected', [
    (['流动资产:', '△应收资金', '△结算备付金', '△拆出资金'], '货币资金'),
    (['交易性金融资产', '衍生金融资产', '应收账款', '应收账款', '应收款项融资'], '应收票据'),
    (['交易性金融负债', '衍生金融负债', '应付账款', '应付账款', '合同负债'], '应付票据'),
    (['无形资产', '开发支岀', '商誉'], '开发支出'),
])
def test_standard_slots_correct_only_subject_and_keep_physical_cells(subjects, expected):
    source = fragment(subjects)
    report = FinancialReport(markdown_file='test.md', statements=[source])
    before = [(c.raw_text, c.value, c.source.model_dump(), c.column_identifier) for r in source.rows for c in r.cells]
    html = source.raw_table_html
    assert repair_subjects(report) == 1
    assert any(r.subject_raw == expected and r.subject_correction for r in source.rows)
    assert before == [(c.raw_text, c.value, c.source.model_dump(), c.column_identifier) for r in source.rows for c in r.cells]
    assert source.raw_table_html == html
    assert repair_subjects(report) == 0
    assert any('科目OCR自动纠错' in message for message in source.extraction_warnings)


def test_other_scope_neighbours_resolve_typo_without_a_specific_alias():
    a = fragment(['其他收益', '营业外支岀', '利润总额'])
    b = fragment(['其他收益', '营业外支出', '利润总额'], scope=Scope.PARENT, number=2)
    report = FinancialReport(markdown_file='test.md', statements=[a, b])
    assert repair_subjects(report) == 1
    assert a.rows[1].subject_raw == '营业外支出'
    assert '另一口径' in a.rows[1].subject_correction['reason']


@pytest.mark.parametrize('subjects', [
    ['其他流动资产', '应收账款', '应收账款', '流动资产合计'],
    ['流动资产:', '受限资金', '交易性金融资产'],
    ['无形资产', '其他非流动资产', '商誉'],
    ['无形资产', '其中:开发支岀', '商誉'],
    ['应收账款', '应收账款'],
])
def test_weak_context_and_legitimate_accounts_are_never_renamed(subjects):
    report = FinancialReport(markdown_file='test.md', statements=[fragment(subjects)])
    assert repair_subjects(report) == 0
    assert [row.subject_raw for row in report.statements[0].rows] == subjects


def test_conflicting_peer_evidence_is_not_guessed():
    a = fragment(['其他收益', '营业外支岀', '利润总额'])
    b = fragment(['其他收益', '营业外支出', '利润总额'], scope=Scope.PARENT, number=2)
    c = fragment(['其他收益', '营业外收入', '利润总额'], scope=Scope.STANDALONE, number=3)
    report = FinancialReport(markdown_file='test.md', statements=[a, b, c])
    assert repair_subjects(report) == 0


def test_subject_edit_and_reset_are_persisted_without_touching_source(tmp_path):
    source = fragment(['流动资产:', '未知资产', '流动资产合计'])
    report = FinancialReport(markdown_file='test.md', statements=[source])
    assemble_logical_tables(report)
    path = tmp_path/'financial_report.json'; path.write_text(report.model_dump_json())
    original = path.read_bytes()
    logical = report.logical_statements[0]
    table = _statement_table(logical, logical.period_blocks, {source.statement_id: source}, {}, 'main', '主表', set())
    row = next(r for r in table['rows'] if r['subject'] == '未知资产')
    identity = row_id(source.statement_id, 1)
    assert row['subject_ids'] == [identity] and row['subject_editable']
    request = ReviewRequest(base_revision=1, subject_overrides=[{'row_id':identity, 'value':'其他流动资产'}])
    payload = validate_request(request, {'tables':[table], 'page_count':3})
    ledger = build_review(path, None, payload, tmp_path/'review', ROOT/'rules')
    saved = read_overlay(ledger)
    assert saved['subject_overrides'][0]['original_subject'] == '未知资产'
    revised = apply_report_overlay(report, saved)
    edited = revised.statements[0].rows[1]
    assert edited.subject_raw == edited.subject_normalized == '其他流动资产'
    assert all(cell.row_subject == '其他流动资产' for cell in edited.cells)
    assert edited.subject_reviewed
    assert path.read_bytes() == original
    assert revised.statements[0].raw_table_html == source.raw_table_html
    assert [c.value for c in edited.cells] == [Decimal('10.25'), Decimal('9.50')]
    reset = build_review(path, ledger, {'base_revision':2, 'reset_subjects':[identity]}, tmp_path/'reset', ROOT/'rules')
    assert read_overlay(reset)['subject_overrides'] == []
    assert apply_report_overlay(report, read_overlay(reset)).statements[0].rows[1].subject_raw == '未知资产'


@pytest.mark.parametrize('value', ['', ' ', '坏\n科目', '坏\x00科目', '坏​科目', '坏 科目', '坏 科目', '字'*201])
def test_subject_rejects_blank_multiline_or_excessive_text(value):
    with pytest.raises(ValueError):
        ReviewRequest(base_revision=1, subject_overrides=[{'row_id':'["f",0]', 'value':value}])


@pytest.mark.parametrize('identity', ['["f",-1]', '["f",true]', '["f","0"]', '{}', 'not-json'])
def test_subject_rejects_invalid_source_identity(identity):
    with pytest.raises(ValueError):
        ReviewRequest(base_revision=1, subject_overrides=[{'row_id':identity, 'value':'货币资金'}])


def test_subject_validation_rejects_sections_and_unknown_rows():
    for identity in ('["f",0]', '["missing",0]'):
        request = ReviewRequest(base_revision=1, subject_overrides=[{'row_id':identity, 'value':'货币资金'}])
        with pytest.raises(ValueError, match='科目行'):
            validate_request(request, {'tables':[{'rows':[{'type':'section', 'cells':{},
                'subject_ids':['["f",0]'], 'subject_editable':False}]}], 'page_count':2})


def test_automatic_correction_never_overwrites_explicit_subject_review():
    source = fragment(['无形资产', '开发支岀', '商誉'])
    source.rows[1].subject_reviewed = True
    report = FinancialReport(markdown_file='test.md', statements=[source])
    assert repair_subjects(report) == 0
