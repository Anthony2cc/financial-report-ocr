"""Input reuse retains source geometry and still invalidates stale artifacts."""
import hashlib
import json
from dataclasses import FrozenInstanceError

import fitz
import pytest

from src import md_parser, ocr_retry
from src.mineru_client import MinerUClient, file_sha256
from src.schema import AmountUnit, Scope, SourceLocation, StatementKind


@pytest.fixture
def retry_case(tmp_path, monkeypatch):
    source = tmp_path / 'source.pdf'
    with fitz.open() as document:
        page = document.new_page(width=100, height=150)
        page.insert_text((10, 20), 'source', fontsize=7)
        document.save(source)
    client = MinerUClient('offline-test', tmp_path / 'cache', offline=True)
    identity = {'source_pdf_sha256': file_sha256(source), 'layout_sha256': 'layout-one',
                'selection': {'statements': [{'scope': 'standalone', 'kind': 'income_statement'}]},
                'page_map': {'1': 4}, 'renderer_code_sha256': 'test-version'}
    renders = []
    render = ocr_retry._retry_subset
    def tracked(*args, **kwargs):
        renders.append(1)
        return render(*args, **kwargs)
    monkeypatch.setattr(ocr_retry, '_retry_subset', tracked)
    def call(**kwargs):
        return ocr_retry._retry_input(client, source, tmp_path / 'retry.pdf', [1], 90,
            {'pdf_info': []}, False, False, identity=identity, model=kwargs.get('model'))
    return call, renders, client, identity, source


def test_retry_input_cache_preserves_pdf_bytes_geometry_and_source(retry_case, tmp_path):
    call, renders, client, identity, source = retry_case
    before = source.read_bytes()
    first, hit = call()
    first_pdf = (tmp_path/'retry.pdf').read_bytes()
    assert not hit
    second, hit = call()
    assert hit and len(renders) == 1 and first == second
    assert (tmp_path/'retry.pdf').read_bytes() == first_pdf
    assert source.read_bytes() == before
    location = SourceLocation(sub_pdf_page_no=1, bbox=[10, 20, 40, 60], bbox_coordinate_system='pdf_points')
    ocr_retry.restore_source_coordinates([md_parser.Block('', location)], {'ocr_page_rotations': second})
    assert location.bbox == [20, 110, 60, 140]


@pytest.mark.parametrize('damage', ['pdf', 'missing_pdf', 'metadata', 'coordinates', 'deskew'])
def test_retry_input_cache_regenerates_corrupt_artifacts(retry_case, damage):
    call, renders, client, *_ = retry_case
    call()
    directory = next((client.cache_dir/'retry_inputs').iterdir())
    if damage == 'pdf':
        (directory/'input.pdf').write_bytes(b'corrupt')
    elif damage == 'missing_pdf':
        (directory/'input.pdf').unlink()
    elif damage == 'metadata':
        (directory/'input.json').write_text('{')
    else:
        metadata = json.loads((directory/'input.json').read_text())
        if damage == 'deskew':
            metadata['transforms']['1']['deskew_degrees'] = .6
        else:
            metadata['transforms']['1']['render_origin'] = [1000, 1000]
        # Even self-consistent JSON hashes cannot bypass physical geometry checks.
        metadata['transforms_sha256'] = hashlib.sha256(json.dumps(metadata['transforms'], sort_keys=True).encode()).hexdigest()
        (directory/'input.json').write_text(json.dumps(metadata))
    _, hit = call()
    assert not hit and len(renders) == 2
    assert call()[1] and len(renders) == 2


@pytest.mark.parametrize('change', ['source', 'layout', 'selection', 'page_map', 'model', 'version', 'isolated_root'])
def test_retry_input_cache_identity_includes_evidence_and_policy(retry_case, monkeypatch, tmp_path, change):
    call, renders, client, identity, source = retry_case
    call()
    kwargs = {}
    if change in ('source', 'layout'):
        identity[change + ('_pdf_sha256' if change == 'source' else '_sha256')] = 'changed'
    elif change == 'selection':
        identity['selection']['statements'][0]['scope'] = 'parent'
    elif change == 'page_map':
        identity['page_map'] = {'1': 17}
    elif change == 'model':
        kwargs['model'] = 'pipeline'
    elif change == 'version':
        monkeypatch.setattr(ocr_retry, '_RETRY_INPUT_VERSION', 999)
    else:
        client.cache_dir = tmp_path/'forced-run-cache'
    assert not call(**kwargs)[1] and len(renders) == 2


def test_page_local_loader_compares_merged_rows_once_and_keeps_original_geometry(tmp_path, monkeypatch):
    header = '<tr><td>项目</td><td>2025年</td></tr>'
    first = '<tr><td>净利润</td><td>10.00</td></tr>'
    second = '<tr><td>其他综合收益</td><td>2.00</td></tr>'
    merged = '<table>' + header + first + second + '</table>'
    html = '<table>' + header + first + '</table>'
    continuation = '<table>' + second + '</table>'
    content = tmp_path/'content.json'
    layout = tmp_path/'layout.json'
    content.write_text(json.dumps([{'type': 'text', 'page_idx': 0, 'text': 'title'},
        {'type': 'table', 'page_idx': 0, 'table_body': merged},
        {'type': 'table', 'page_idx': 1, 'table_body': ''}]))
    layout.write_text(json.dumps({'pdf_info': [{'page_idx': index, 'page_size': [100, 150],
        'preproc_blocks': [{'type': 'table', 'html': body, 'bbox': [0, 0, 90, 140]}]}
        for index, body in enumerate((html, continuation))]}))
    reads, parses = [], []
    original_read, original_soup = type(content).read_text, md_parser.BeautifulSoup
    def read(path, *args, **kwargs):
        if path == content: reads.append(path)
        return original_read(path, *args, **kwargs)
    def soup(body, *args, **kwargs):
        parses.append(body)
        return original_soup(body, *args, **kwargs)
    monkeypatch.setattr(type(content), 'read_text', read)
    monkeypatch.setattr(md_parser, 'BeautifulSoup', soup)
    blocks = md_parser._load_page_local_tables(layout, content, {'1': 7, '2': 8})
    tables = [b for b in blocks if b.table_html]
    assert [b.table_html for b in tables] == [html, continuation]
    assert len(reads) == 1 and parses == [merged, html, continuation]
    parsed = md_parser._parse_table(tables[0], StatementKind.INCOME_STATEMENT, Scope.STANDALONE,
        '利润表', AmountUnit.YUAN, '元', 1)
    assert not md_parser._unrelated_table(tables[0])
    assert len(parses) == 3  # Extraction reuses the already parsed single-table view.
    assert parsed.rows[0].cells[0].raw_text == '10.00'
    assert parsed.rows[0].cells[0].source.original_pdf_page_no == 7
    assert tables[1].source.original_pdf_page_no == 8
    assert tables[0].source.bbox == [0, 0, 90, 140]


def test_single_table_fast_path_does_not_hide_multiple_tables_in_one_page_block(tmp_path):
    first = '<table><tr><td>净利润</td><td>10</td></tr></table>'
    second = '<TABLE><tr><td>其他综合收益</td><td>2</td></tr></TABLE>'
    content = [{'type': 'table', 'page_idx': 0, 'table_body': first + second,
                'table_caption': ['单体利润表'], 'bbox': [0, 0, 900, 900]}]
    blocks = md_parser._load_content_blocks(tmp_path / 'unused.json', {'1': 7}, content=content)
    tables = [block for block in blocks if block.table_html]
    assert len(tables) == 2
    assert [block.matrix for block in tables] == [(('净利润', '10'),), (('其他综合收益', '2'),)]
    assert any('单体利润表' in block.text for block in blocks if not block.table_html)
    assert all(block.source.original_pdf_page_no == 7 for block in tables)
    assert all(block.source.content_block_index == 0 for block in tables)
    assert tables[0].source is not tables[1].source


def test_table_view_is_immutable_and_invalidates_if_html_changes():
    block = md_parser.Block('', SourceLocation(), '<table><tr><td rowspan="bad" colspan="3"> x </td><td>y</td></tr></table>')
    first = block.table_view
    assert first.matrix == ((' x ', 'y'),)
    with pytest.raises(FrozenInstanceError):
        first.text = 'changed'
    with pytest.raises(TypeError):
        first.matrix[0][0] = 'changed'
    mutable = md_parser.expand_html_table(block.table_html)
    mutable[0][0] = 'changed'
    assert first.matrix[0][0] == ' x '
    block.table_html = '<table><tr><td>new</td></tr></table>'
    assert block.table_view is not first and block.table_view.matrix == (('new',),)
