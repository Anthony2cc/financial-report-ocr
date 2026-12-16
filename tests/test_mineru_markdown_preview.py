import json

from fastapi.testclient import TestClient

from src.biff8_writer import sha256
from webapp.app import create_app
from webapp.config import Settings
from webapp.markdown_preview import render_mineru_markdown


def test_mineru_markdown_preview_renders_tables_but_escapes_source_html():
    source = '''## 资产负债表
说明 **重点** 和 `代码`。

<table onclick="alert(1)"><tr><td>项目</td><td>金额</td></tr><tr><td>现金</td><td rowspan="2" onmouseover="alert(2)">1,234</td></tr></table>

<script>alert('outside')</script>

![](https://attacker.example/image.png)
'''

    page = render_mineru_markdown(source, title='报告 <script>bad</script>.pdf', job_id='a' * 32)

    assert '<h2>资产负债表</h2>' in page
    assert '<strong>重点</strong>' in page and '<code>代码</code>' in page
    assert '<table class="mineru-table">' in page
    assert '<th>项目</th><th>金额</th>' in page
    assert '<td rowspan="2">1,234</td>' in page
    rendered = page.split('<details class="raw-source">', 1)[0]
    assert '<table onclick=' not in rendered and '<td rowspan="2" onmouseover=' not in rendered
    assert '<script>' not in page
    assert "&lt;script&gt;alert('outside')&lt;/script&gt;" in page
    assert 'src="https://attacker.example/image.png"' not in page
    assert 'https://attacker.example/image.png' not in rendered
    assert 'https://attacker.example/image.png' in page  # preserved only in the escaped raw source
    assert '查看原始 Markdown' in page and '<pre>## 资产负债表' in page


def test_initial_markdown_preview_endpoint_and_raw_source_are_available(tmp_path):
    data = tmp_path / 'data'
    settings = Settings(data=data, cache=tmp_path / 'cache',
                        token_file=tmp_path / 'missing-token', offline=True,
                        local_probe='none')
    app = create_app(settings, start_worker=False)
    job_id = 'a' * 32
    job_root = data / 'jobs' / job_id
    job_root.mkdir(parents=True)
    source_pdf = job_root / 'source.pdf'
    source_pdf.write_bytes(b'pdf-placeholder')
    app.state.store.create_many([{
        'id': job_id,
        'filename': '报告.pdf',
        'pdf_sha256': sha256(source_pdf),
        'config': {'ui': {}, 'page_config': {}},
    }])
    phase1 = job_root / 'revisions' / '0001' / 'attempt_001' / 'phase1'
    phase1.mkdir(parents=True)
    markdown_path = job_root / 'cache' / 'mineru' / 'full.md'
    markdown_path.parent.mkdir(parents=True)
    markdown = '## 利润表\n\n<table><tr><td>收入</td></tr></table>\n'
    markdown_path.write_text(markdown, encoding='utf-8')
    (phase1 / 'run_summary.json').write_text(json.dumps({
        'initial_markdown_path': str(markdown_path),
    }), encoding='utf-8')
    app.state.store.stage({'job_id': job_id, 'revision': 1}, 'ocr', 'OCR 完成', phase1)

    with TestClient(app) as client:
        preview = client.get(f'/api/jobs/{job_id}/source.md/preview')
        raw = client.get(f'/api/jobs/{job_id}/source.md')

    assert preview.status_code == 200
    assert 'text/html' in preview.headers['content-type']
    assert '<table class="mineru-table">' in preview.text
    assert '展开原始 Markdown 文本' in preview.text
    assert "default-src 'self'" in preview.headers['content-security-policy']
    assert raw.status_code == 200
    assert 'text/markdown' in raw.headers['content-type']
    assert raw.text == markdown
    assert raw.headers['x-content-type-options'] == 'nosniff'


def test_markdown_preview_rejects_paths_outside_job_directory(tmp_path):
    data = tmp_path / 'data'
    settings = Settings(data=data, cache=tmp_path / 'cache',
                        token_file=tmp_path / 'missing-token', offline=True,
                        local_probe='none')
    app = create_app(settings, start_worker=False)
    job_id = 'b' * 32
    job_root = data / 'jobs' / job_id
    job_root.mkdir(parents=True)
    source_pdf = job_root / 'source.pdf'
    source_pdf.write_bytes(b'pdf-placeholder')
    app.state.store.create_many([{
        'id': job_id,
        'filename': '报告.pdf',
        'pdf_sha256': sha256(source_pdf),
        'config': {'ui': {}, 'page_config': {}},
    }])
    phase1 = job_root / 'attempt' / 'phase1'
    phase1.mkdir(parents=True)
    outside = tmp_path / 'outside.md'
    outside.write_text('sensitive text', encoding='utf-8')
    (phase1 / 'run_summary.json').write_text(json.dumps({
        'markdown_path': str(outside),
    }), encoding='utf-8')
    app.state.store.stage({'job_id': job_id, 'revision': 1}, 'ocr', 'OCR 完成', phase1)

    with TestClient(app) as client:
        response = client.get(f'/api/jobs/{job_id}/source.md/preview')

    assert response.status_code == 409
    assert '不属于此任务' in response.text
