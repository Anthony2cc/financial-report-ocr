"""Recovery retains original source evidence and requires real table boundaries."""
import hashlib
import json
from pathlib import Path

import fitz
import pytest
from bs4 import BeautifulSoup

from src.md_assembly import _inherit_sibling_main_headers, assemble_fragments
from src.md_parser import (Block, _column_scope, _load_page_local_tables, _parse_table, _scope)
from src.ocr_retry import collapsed_table_pages, restore_source_coordinates, _retry_subset
from src.schema import (AmountUnit, Column, FinancialCell, FinancialReport, FinancialStatement,
                        Scope, SourceLocation, StatementKind, StatementRow)
from src.logical_tables import assemble_logical_tables


def block(html, page):
    return Block(BeautifulSoup(html, 'html.parser').get_text(' '),
                 SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html)


def equity(period, ending=True):
    return ('<table><tr><td rowspan="2">项目</td><td colspan="2">' + period + '</td></tr>'
            '<tr><td>实收资本</td><td>所有者权益合计</td></tr>'
            '<tr><td>一、上年年末余额</td><td>10</td><td>10</td></tr>'
            '<tr><td>三、本年增减变动金额</td><td>1</td><td>1</td></tr>'
            + ('<tr><td>四、本年年末余额</td><td>11</td><td>11</td></tr>' if ending else '') + '</table>')


@pytest.mark.parametrize('complete', [True, False])
def test_buffered_prior_equity_retains_own_period_even_without_recognized_terminal(complete):
    report = FinancialReport(markdown_file='synthetic')
    manifest = {'statements': [{'kind': 'equity_changes', 'scope': 'standalone',
                               'core_pages': [1], 'buffered_pages': [1, 2]}]}
    assemble_fragments(report, [block(equity('本年金额'), 1), block(equity('上年金额', complete), 2)],
                       manifest, '单位：元')
    assert len(report.statements) == 2
    prior = report.statements[1]
    assert prior.admission == ('confirmed_buffer' if complete else 'detected_buffer')
    assert {c.period_role for c in prior.columns} == {'prior'}
    assert prior.terminal_observed is complete
    assert prior.raw_table_html == equity('上年金额', complete)
    assert len(prior.rows) == (3 if complete else 2)
    # Completeness can confirm a buffered table without linking two annual
    # matrices as a continuation; a truncated neighbor stays unconfirmed.
    assert prior.continuation_of is None


def test_adjacent_explicit_annual_equity_tables_are_not_joined_as_continuations():
    report = FinancialReport(markdown_file='synthetic')
    manifest = {'statements': [{'kind': 'equity_changes', 'scope': 'standalone',
                               'core_pages': [1], 'buffered_pages': [1, 2]}]}
    assemble_fragments(report, [block(equity('2024年度'), 1), block(equity('2023年度'), 2)],
                       manifest, '单位：元')
    assert len(report.statements) == 2
    assert report.statements[0].continuation_of is None
    assert report.statements[1].continuation_of is None


def test_current_only_slices_vertical_multi_year_equity_milestones_and_preserves_source_rows():
    body = ('<table><tr><td>项目</td><td>实收资本</td></tr>'
            '<tr><td>2022年1月1日余额</td><td>10</td></tr>'
            '<tr><td>2022年度增减变动金额</td><td>2</td></tr>'
            '<tr><td>2022年12月31日余额</td><td>12</td></tr>'
            '<tr><td>2023年1月1日余额</td><td>12</td></tr>'
            '<tr><td>2023年度增减变动金额</td><td></td></tr>'
            '<tr><td>所有者投入资本</td><td>3</td></tr>'
            '<tr><td>2023年12月31日余额</td><td>15</td></tr></table>')
    statement = _parse_table(block(body, 1), StatementKind.EQUITY_CHANGES,
                             Scope.STANDALONE, '所有者权益变动表', AmountUnit.YUAN, '元', 1)
    assert {column.period for column in statement.columns} == {'2023'}
    assert {column.period_role for column in statement.columns} == {'current'}
    assert [row.subject_normalized for row in statement.rows] == [
        '上年年末余额', '本年年初余额', '三、本年增减变动金额',
        '所有者投入资本', '本年年末余额']
    assert statement.rows[2].row_type == 'section'
    assert [row.cells[0].source.table_row_index for row in statement.rows] == [3, 4, 5, 6, 7]


def test_vertical_equity_slice_uses_prior_year_end_when_current_opening_is_missing():
    body = ('<table><tr><td>项目</td><td>实收资本</td></tr>'
            '<tr><td>2022年1月1日余额</td><td>10</td></tr>'
            '<tr><td>2022年度增减变动额</td><td>2</td></tr>'
            '<tr><td>2022年12月31日余额</td><td>12</td></tr>'
            '<tr><td>2023年度增减变动额</td><td>3</td></tr>'
            '<tr><td>2023年12月31日余额</td><td>15</td></tr></table>')
    statement = _parse_table(block(body, 1), StatementKind.EQUITY_CHANGES,
                             Scope.STANDALONE, '所有者权益变动表', AmountUnit.YUAN, '元', 1)
    assert [row.subject_normalized for row in statement.rows] == [
        '本年年初余额', '本年增减变动金额', '本年年末余额']
    assert [row.subject_raw for row in statement.rows] == [
        '2022年12月31日余额', '2023年度增减变动额', '2023年12月31日余额']
    assert [row.cells[0].source.table_row_index for row in statement.rows] == [3, 4, 5]


def test_vertical_equity_slice_retains_adjustments_between_year_end_and_opening():
    body = ('<table><tr><td>项目</td><td>实收资本</td></tr>'
            '<tr><td>2022年1月1日余额</td><td>10</td></tr>'
            '<tr><td>2022年度增减变动金额</td><td>2</td></tr>'
            '<tr><td>2022年12月31日余额</td><td>12</td></tr>'
            '<tr><td>加：会计政策变更</td><td>2</td></tr>'
            '<tr><td>2023年1月1日余额</td><td>14</td></tr>'
            '<tr><td>2023年度增减变动金额</td><td>3</td></tr>'
            '<tr><td>2023年12月31日余额</td><td>17</td></tr></table>')
    statement = _parse_table(block(body, 1), StatementKind.EQUITY_CHANGES,
                             Scope.STANDALONE, '所有者权益变动表', AmountUnit.YUAN, '元', 1)
    assert [row.subject_raw for row in statement.rows] == [
        '2022年12月31日余额', '加：会计政策变更', '2023年1月1日余额',
        '2023年度增减变动金额', '2023年12月31日余额']
    assert [row.subject_normalized for row in statement.rows] == [
        '上年年末余额', '加:会计政策变更', '本年年初余额',
        '本年增减变动金额', '本年年末余额']
    assert [row.cells[0].source.table_row_index for row in statement.rows] == [3, 4, 5, 6, 7]


def test_subject_normalization_removes_paired_signs_net_suffix_and_glued_note_citations():
    from src.md_parser import normalize_subject
    assert normalize_subject('营业利润/(亏损)')[0] == '营业利润'
    assert normalize_subject('经营活动产生/(使用)的现金流量-净额')[0] == '经营活动产生的现金流量'
    assert normalize_subject('七收到其他与经营活动有关的现金(35)(e)')[0] == '收到其他与经营活动有关的现金'


def test_equity_header_missing_project_cell_shifts_secondary_header_rows_without_changing_source():
    body = ('<table><tr><td>附注</td><td>2024年度</td><td>本期金额</td><td></td><td></td></tr>'
            '<tr><td>行次</td><td>实收资本</td><td>资本公积</td><td>盈余公积</td><td></td></tr>'
            '<tr><td>一、上年年末余额</td><td>1</td><td>10</td><td>20</td><td>30</td></tr>'
            '<tr><td>二、本年年初余额</td><td>2</td><td>11</td><td>21</td><td>31</td></tr>'
            '<tr><td>三、本年增减变动金额</td><td>3</td><td>12</td><td>22</td><td>32</td></tr>'
            '<tr><td>四、本年年末余额</td><td>4</td><td>13</td><td>23</td><td>33</td></tr></table>')
    statement = _parse_table(block(body, 1), StatementKind.EQUITY_CHANGES,
                             Scope.STANDALONE, '所有者权益变动表', AmountUnit.YUAN, '元', 1)
    assert statement.raw_table_html == body
    assert [column.matrix_column_index for column in statement.columns] == [2, 3, 4]
    assert [column.header_path[-1] for column in statement.columns] == ['实收资本', '资本公积', '盈余公积']
    assert [row.cells[-1].value for row in statement.rows] == [30, 31, 32, 33]
    assert statement.rows[0].cells[-1].source.table_column_index == 4


def test_same_cell_period_and_scope_titles_are_recognized_without_company_name_false_positives():
    from src.schema import Scope
    assert _scope('2023年度公司所有者权益变动表') == Scope.PARENT
    assert _scope('2023年度合并及公司所有者权益变动表') == Scope.UNKNOWN
    assert _scope('某某集团公司资产负债表') == Scope.UNKNOWN
    assert _column_scope(['2023年12月31日 合并']) == Scope.CONSOLIDATED
    assert _column_scope(['2023年12月31日 公司']) == Scope.PARENT
    assert _column_scope(['2023年度公司']) == Scope.PARENT


def _headerless_main_fragment(column_indices):
    columns = [Column(identifier=f'column_{index + 1}', label=f'未识别列{index + 1}',
                      matrix_column_index=index) for index in column_indices]
    cells = [FinancialCell(raw_text='10', value=10, unit=AmountUnit.YUAN,
        table_kind=StatementKind.CASH_FLOW, table_name='现金流量表', scope=Scope.UNKNOWN,
        row_subject='经营活动现金流入小计', column_identifier=column.identifier,
        column_label=column.label,
        source=SourceLocation(original_pdf_page_no=7, table_row_index=1,
                              table_column_index=column.matrix_column_index))
        for column in columns]
    fragment = FinancialStatement(statement_id='cash-flow', kind=StatementKind.CASH_FLOW,
        scope=Scope.UNKNOWN, title='合并及公司现金流量表', columns=columns,
        rows=[StatementRow(subject_raw='经营活动现金流入小计',
                           subject_normalized='经营活动现金流入小计', cells=cells)],
        original_pdf_pages=[7])
    source = Block('合并及公司现金流量表', SourceLocation(original_pdf_page_no=7))
    return fragment, source


def _paired_income_siblings(column_indices):
    definitions = {
        1: ('2024年度合并本期金额', ['2024年度', '合并', '本期金额'],
            Scope.CONSOLIDATED, '2024', 'current'),
        2: ('2024年度公司本期金额', ['2024年度', '公司', '本期金额'],
            Scope.PARENT, '2024', 'current'),
        3: ('2023年度合并上期金额', ['2023年度', '合并', '上期金额'],
            Scope.CONSOLIDATED, '2023', 'prior'),
        4: ('2023年度公司上期金额', ['2023年度', '公司', '上期金额'],
            Scope.PARENT, '2023', 'prior'),
    }
    peers = []
    for scope in (Scope.CONSOLIDATED, Scope.PARENT):
        columns = []
        for index in column_indices:
            label, path, column_scope, period, period_role = definitions[index]
            if column_scope != scope:
                continue
            columns.append(Column(identifier=f'column_{index + 1}', label=label,
                header_path=path, role=period_role, period=period,
                matrix_column_index=index, scope=scope, period_role=period_role,
                period_evidence=[period]))
        peers.append(FinancialStatement(statement_id=f'income-{scope.value}',
            kind=StatementKind.INCOME_STATEMENT, scope=scope,
            title=f'{scope.value}利润表', columns=columns,
            original_pdf_pages=[7], raw_table_html='same dual-scope income source'))
    return peers


def test_missing_main_table_headers_inherit_matching_sibling_columns_by_source_index():
    indices = [1, 2, 3, 4]
    fragment, source = _headerless_main_fragment(indices)
    report = FinancialReport(markdown_file='synthetic',
                             statements=_paired_income_siblings(indices))

    assert _inherit_sibling_main_headers(report, fragment, source, Scope.UNKNOWN,
                                         lambda text: ''.join(str(text).split()))
    expected = {
        1: ('2024年度合并本期金额', Scope.CONSOLIDATED, '2024', 'current'),
        2: ('2024年度公司本期金额', Scope.PARENT, '2024', 'current'),
        3: ('2023年度合并上期金额', Scope.CONSOLIDATED, '2023', 'prior'),
        4: ('2023年度公司上期金额', Scope.PARENT, '2023', 'prior'),
    }
    for column in fragment.columns:
        label, scope, period, role = expected[column.matrix_column_index]
        assert (column.label, column.scope, column.period, column.period_role) == (
            label, scope, period, role)
        assert column.header_path
    assert {cell.scope for cell in fragment.rows[0].cells} == {
        expected[column.matrix_column_index][1] for column in fragment.columns}
    assert any('参考同一报告其他主表' in warning for warning in fragment.extraction_warnings)


def test_missing_main_table_headers_do_not_inherit_when_source_columns_differ():
    peer_indices = [1, 2, 3, 4]
    fragment, source = _headerless_main_fragment([1, 2, 3, 5])
    report = FinancialReport(markdown_file='synthetic',
                             statements=_paired_income_siblings(peer_indices))

    assert not _inherit_sibling_main_headers(report, fragment, source, Scope.UNKNOWN,
                                             lambda text: ''.join(str(text).split()))
    assert all(not column.header_path and column.scope is None and column.period is None
               for column in fragment.columns)
    assert all(cell.scope == Scope.UNKNOWN for cell in fragment.rows[0].cells)


@pytest.mark.parametrize('direction', ['left', 'right'])
@pytest.mark.parametrize('coordinate_system', ['pdf_points', 'mineru_layout'])
def test_rotated_vertical_page_orders_side_title_before_table(tmp_path, direction, coordinate_system):
    table_html = '<table><tr><td>项目</td><td>本期金额</td></tr><tr><td>净利润</td><td>10</td></tr></table>'
    title_bbox = [75, 320, 90, 450] if direction == 'left' else [570, 320, 585, 450]
    date_bbox = [100, 300, 112, 355] if direction == 'left' else [556, 300, 568, 355]
    layout = {'pdf_info': [{
        'page_idx': 0,
        'page_size': [595, 842],
        'preproc_blocks': [
            {'type': 'text', 'bbox': title_bbox, 'lines': [{'bbox': title_bbox,
             'spans': [{'content': '现金流量表'}]}]},
            {'type': 'text', 'bbox': date_bbox, 'lines': [{'bbox': date_bbox,
             'spans': [{'content': '2023年度'}]}]},
            {'type': 'table', 'bbox': [120, 50, 555, 790],
             'blocks': [{'type': 'table_body', 'html': table_html}]},
        ],
    }]}
    layout_path, content_path = tmp_path / 'layout.json', tmp_path / 'content.json'
    layout_path.write_text(json.dumps(layout), encoding='utf-8')
    content_path.write_text('[]', encoding='utf-8')
    source_bbox = title_bbox if coordinate_system == 'pdf_points' else [
        value * 1000 / (595 if index % 2 == 0 else 842) for index, value in enumerate(title_bbox)]
    heading = Block('现金流量表', SourceLocation(sub_pdf_page_no=1, original_pdf_page_no=1,
                                                bbox=source_bbox, bbox_coordinate_system=coordinate_system))
    blocks = _load_page_local_tables(layout_path, content_path, {'1': 1}, content_blocks=[heading])
    assert blocks[0] is heading
    assert next(block for block in blocks if block.table_html).table_html == table_html


def test_continuation_heading_cannot_join_disjoint_explicit_equity_years():
    report = FinancialReport(markdown_file='synthetic')
    manifest = {'statements': [{'kind': 'equity_changes', 'scope': 'standalone',
                               'core_pages': [1], 'buffered_pages': [1, 2]}]}
    caption = Block('所有者权益变动表续表', SourceLocation(original_pdf_page_no=2))
    assemble_fragments(report, [block(equity('2024年度'), 1), caption, block(equity('2023年度'), 2)],
                       manifest, '单位：元')
    assert len(report.statements) == 2
    assert report.statements[1].continuation_of is None


def test_equivalent_explicit_equity_period_spellings_can_continue():
    report = FinancialReport(markdown_file='synthetic')
    manifest = {'statements': [{'kind': 'equity_changes', 'scope': 'standalone',
                               'core_pages': [1], 'buffered_pages': [1, 2]}]}
    caption = Block('所有者权益变动表续表', SourceLocation(original_pdf_page_no=2))
    assemble_fragments(report, [block(equity('2024年度'), 1), caption,
                                block(equity('2024年12月31日'), 2)], manifest, '单位：元')
    assert len(report.statements) == 2
    assert report.statements[1].continuation_of == report.statements[0].statement_id


def test_new_supplement_table_can_follow_an_unrelated_note_on_same_page():
    body = ('<table><tr><td colspan="3">现金流量表补充资料</td></tr>'
            '<tr><td>项目</td><td>本期发生额</td><td>上期发生额</td></tr>'
            '<tr><td>净利润</td><td>10</td><td>8</td></tr>'
            '<tr><td>固定资产折旧</td><td>2</td><td>1</td></tr>'
            '<tr><td>经营活动产生的现金流量净额</td><td>12</td><td>9</td></tr></table>')
    report = FinancialReport(markdown_file='synthetic')
    heading = Block('43、租赁', SourceLocation(original_pdf_page_no=1))
    manifest = {'statements': [{'kind': 'cash_flow_supplement', 'scope': 'standalone',
                               'core_pages': [1], 'buffered_pages': [1]}]}
    assemble_fragments(report, [heading, block(body, 1)], manifest, '单位：元')
    assert len(report.statements) == 1
    assert not report.structural_diagnostics


def test_composition_is_excluded_without_losing_cash_change():
    def fragment(html, n):
        return _parse_table(block(html, n), StatementKind.CASH_FLOW_SUPPLEMENT,
                            Scope.STANDALONE, '补充资料', AmountUnit.YUAN, '元', n)
    first = fragment('<table><tr><td>项目</td><td>本期发生额</td><td>上期发生额</td></tr>'
                     '<tr><td>现金的期末余额</td><td>12</td><td>9</td></tr>'
                     '<tr><td>现金及现金等价物净增加额</td><td>2</td><td>1</td></tr></table>', 1)
    second = fragment('<table><tr><td>项目</td><td>期末余额</td><td>期初余额</td></tr>'
                      '<tr><td>现金</td><td>12</td><td>9</td></tr>'
                      '<tr><td>其中：库存现金</td><td>1</td><td>1</td></tr>'
                      '<tr><td>可随时用于支付的银行存款</td><td>11</td><td>8</td></tr></table>', 2)
    assert second is None
    report = FinancialReport(markdown_file='synthetic', statements=[first])
    assemble_logical_tables(report)
    assert {s.subtable_type for logical in report.logical_statements for s in logical.subtables} == {'cash_change'}


def test_retry_detector_requires_collapsed_table_not_normal_merged_header(tmp_path):
    damaged = '<table><tr><td rowspan="20" colspan="8">项目</td><td></td></tr>' + '<tr><td></td></tr>' * 19 + '</table>'
    normal = equity('本年金额')
    layout = {'pdf_info': [{'page_idx': i, 'preproc_blocks': [{'html': html}]} for i, html in enumerate([normal, damaged])]}
    path = tmp_path / 'layout.json';path.write_text(json.dumps(layout))
    assert collapsed_table_pages(path) == [2]


@pytest.mark.parametrize('angle, bbox', [(90, [10, 20, 110, 60]), (270, [10, 20, 110, 60])])
def test_rotation_is_baked_and_original_coordinates_remain_recoverable(tmp_path, angle, bbox):
    original, retry = tmp_path / 'original.pdf', tmp_path / 'retry.pdf'
    with fitz.open() as document:
        page = document.new_page(width=200, height=300)
        page.insert_text((20, 40), 'source')
        document.save(original)
    before = hashlib.sha256(original.read_bytes()).hexdigest()
    rotations = _retry_subset(original, retry, [1], angle, {"pdf_info": []}, False)
    with fitz.open(retry) as document:
        assert document[0].rotation == 0
        assert tuple(document[0].rect) == (0, 0, 300, 200)
        assert document[0].get_images()
    assert hashlib.sha256(original.read_bytes()).hexdigest() == before
    source = SourceLocation(sub_pdf_page_no=1, original_pdf_page_no=17, bbox=bbox, bbox_coordinate_system='pdf_points')
    restore_source_coordinates([Block('', source)], {'ocr_page_rotations': rotations})
    expected = [20, 190, 60, 290] if angle == 90 else [140, 10, 180, 110]
    assert source.bbox == expected
    assert source.original_pdf_page_no == 17


@pytest.mark.parametrize('initial_failure', [None, 'offline_cache_miss', 'missing_layout'])
def test_recovery_only_replaces_bad_pages_and_retains_raw_attempts(tmp_path, initial_failure):
    from src.pdf_processor import PDFSelection
    from src.mineru_client import MinerUResult, MinerUError
    from dataclasses import replace
    from src.ocr_retry import recover_tables
    damaged = '<table><tr><td rowspan="20" colspan="8">项目</td><td></td></tr>' + '<tr><td></td></tr>' * 19 + '</table>'
    good = '<table><tr><td>项目</td><td>2025年</td></tr>' + '<tr><td>数额</td><td>10.00</td></tr>' * 12 + '</table>'
    pdf = tmp_path / 'selected.pdf'
    with fitz.open() as document:
        document.new_page(width=200, height=300)
        document.new_page(width=200, height=300)
        document.save(pdf)
    def result(folder, tables, text):
        folder.mkdir()
        layout = folder / 'layout.json'; content = folder / 'content_list.json'; markdown = folder / 'full.md'
        layout.write_text(json.dumps({'pdf_info': [{'page_idx': i, 'page_size': [200, 300],
                          'preproc_blocks': [{'type': 'table', 'bbox': [10, 10, 190, 290], 'html': body}]}
                          for i, body in enumerate(tables)]}))
        content.write_text(json.dumps([{'page_idx': i, 'type': 'text', 'text': t} for i, t in enumerate(text)]))
        markdown.write_text('RAW ORIGINAL UNCHANGED')
        return MinerUResult('original-hash', folder, markdown, content, layout, folder / 'meta.json', True)
    original = result(tmp_path / 'raw', [good, damaged], ['keep this original page', 'old broken page'])
    candidate = result(tmp_path / 'new', [good], ['recovered title'])
    class Client:
        calls = 0
        def parse(self, path):
            self.calls += 1
            with fitz.open(path) as document:
                assert len(document) == 1
            if self.calls == 1 and initial_failure == 'offline_cache_miss':
                raise MinerUError('Offline cache miss')
            if self.calls == 1 and initial_failure == 'missing_layout':
                return replace(candidate, layout_path=None)
            return candidate
    client = Client()
    selection = PDFSelection(pdf, tmp_path / 'page_map.json', tmp_path / 'selection.json',
                             {'1': 7, '2': 8},
                             {'statements': [{'scope': 'standalone', 'kind': 'income_statement',
                                              'core_pages': [7, 8], 'buffered_pages': [7, 8]}]})
    recovered, attempts, rotations = recover_tables(client, original, selection, tmp_path / 'out')
    assert client.calls == (2 if initial_failure else 1)
    assert recovered.pdf_sha256 == original.pdf_sha256
    assert original.markdown_path.read_text() == 'RAW ORIGINAL UNCHANGED'
    assert json.loads(recovered.content_list_path.read_text()) == [
        {'page_idx': 0, 'type': 'text', 'text': 'keep this original page'},
        {'page_idx': 1, 'type': 'text', 'text': 'recovered title'}]
    assert attempts[-1]['accepted_pages'] == [2]
    assert set(rotations) == {'2'}


def test_cropped_rotated_source_bbox_uses_page_offset():
    source = SourceLocation(sub_pdf_page_no=1, bbox=[0, 0, 20, 40], bbox_coordinate_system='pdf_points')
    restore_source_coordinates([Block('', source)], {'ocr_page_rotations': {'1': {
        'clockwise_degrees': 90, 'original_width': 200, 'original_height': 300,
        'rotated_crop': [10, 30, 210, 130]}}})
    assert source.bbox == [30, 270, 70, 290]


def test_alternate_ocr_model_keeps_offline_policy_and_uses_separate_cache(tmp_path):
    from src.mineru_client import MinerUClient
    original = MinerUClient('synthetic-test-token', tmp_path, offline=True, timeout=12)
    alternate = original.with_model('pipeline')
    assert alternate.offline and alternate.timeout == 12
    assert alternate.session is original.session
    assert alternate.cache_dir == original.cache_dir
    assert alternate.options_hash != original.options_hash
    assert original.options['model_version'] == 'vlm'


def test_deskew_coordinates_round_trip():
    correction = .6
    original_region = fitz.Rect(50, 100, 200, 140)
    matrix = fitz.Matrix(1, 1).prerotate(correction)
    rotated = original_region * matrix
    origin = [10, 20]
    box = [rotated.x0-origin[0], rotated.y0-origin[1], rotated.x1-origin[0], rotated.y1-origin[1]]
    source = SourceLocation(sub_pdf_page_no=1, bbox=box, bbox_coordinate_system='pdf_points')
    restore_source_coordinates([Block('', source)], {'ocr_page_rotations': {'1': {
        'clockwise_degrees': 90, 'original_width': 300, 'original_height': 400,
        'deskew_degrees': correction, 'render_origin': origin}}})
    # Axis-aligned bounding-box inversion conservatively encloses the source.
    restored = fitz.Rect(source.bbox)
    assert restored.contains(fitz.Rect(100, 200, 140, 350))
    assert restored.width < 45 and restored.height < 155


def test_normalized_crop_coordinates_use_retry_page_dimensions():
    source = SourceLocation(sub_pdf_page_no=1, bbox=[0, 0, 1, 1], bbox_coordinate_system='normalized')
    restore_source_coordinates([Block('', source)], {'ocr_page_rotations': {'1': {
        'clockwise_degrees': 90, 'original_width': 200, 'original_height': 300,
        'rotated_crop': [10, 30, 210, 130], 'retry_width': 200, 'retry_height': 100}}})
    assert source.bbox == [30, 90, 130, 290]


def test_page_recovery_inventory_keeps_distinct_periods_and_complete_rows():
    from src.ocr_retry import _table_signatures
    def table(period, omit=False):
        return ('<table><tr><td>项目</td><td>' + period + '</td></tr>'
                + ''.join('<tr><td>科目%d</td><td>10.00</td></tr>' % i for i in range(11 if omit else 12))
                + '</table>')
    expected = _table_signatures([table('2025年度'), table('2024年度')], {'income_statement'})
    incomplete = _table_signatures([table('2025年度', True)], {'income_statement'})
    assert len(expected) == 2 and len(incomplete) == 1
    assert any(not any(k == ck and p == cp and rows <= cr for ck, cp, cr in incomplete)
               for k, p, rows in expected)
