"""Verify a local distribution ZIP offline using synthetic self-contained fixtures."""

import argparse
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

import fitz


ROOT = Path(__file__).resolve().parents[1]
CALLER = Path('/tmp' if os.name == 'posix' else tempfile.gettempdir()).resolve()
KIT = '财报OCR工具包'
GUARD = '''
from pathlib import Path
import os
import sys

def mark(event):
    with open(os.environ['ACCEPTANCE_TRACE'], 'a', encoding='utf-8') as stream:
        stream.write(event + '\\n')

def reject(event):
    mark('forbidden: ' + event)
    os._exit(93)

def audit(event, args):
    if event.startswith('socket.') and event not in ('socket.__new__', 'socket.bind'):
        reject(event)

sys.addaudithook(audit)
mark('network-guard')
if sys.argv[0] == '-m' and Path.cwd() == Path(os.environ['ACCEPTANCE_APP']):
    mark('runner-guard')
    if os.environ.get('ACCEPTANCE_NO_OCR') == '1':
        sys.path.insert(0, str(Path.cwd()))
        from src import mineru_client, pipeline
        sys.path.pop(0)
        mineru_client.MinerUClient.__init__ = lambda *args, **kwargs: reject('MinerUClient.__init__')
        pipeline.run_pipeline = lambda *args, **kwargs: reject('run_pipeline')
        mark('overlay-guard')
'''


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path: Path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def relative(path: Path) -> str:
    return os.path.relpath(path, CALLER)


def write_request(path: Path, payload) -> str:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8-sig')
    return relative(path)


def _html_table(rows):
    return '<table>' + ''.join(
        '<tr>' + ''.join(f'<td>{cell}</td>' for cell in row) + '</tr>'
        for row in rows
    ) + '</table>'


def _equity_html(rows):
    header = (
        '<tr><th rowspan="2">项目</th><th colspan="3">2025年度</th><th colspan="3">2024年度</th></tr>'
        '<tr><th>实收资本</th><th>未分配利润</th><th>所有者权益合计</th>'
        '<th>实收资本</th><th>未分配利润</th><th>所有者权益合计</th></tr>'
    )
    body = ''.join('<tr>' + ''.join(f'<td>{cell}</td>' for cell in row) + '</tr>' for row in rows)
    return '<table>' + header + body + '</table>'


def _synthetic_statements():
    bs_rows = [
        ['项目', '2025年12月31日', '2024年12月31日'],
        ['流动资产：', '', ''],
        ['货币资金', '100.00', '80.00'],
        ['流动资产合计', '100.00', '80.00'],
        ['非流动资产：', '', ''],
        ['固定资产', '0.00', '0.00'],
        ['非流动资产合计', '0.00', '0.00'],
        ['资产总计', '100.00', '80.00'],
        ['流动负债：', '', ''],
        ['应付账款', '0.00', '0.00'],
        ['流动负债合计', '0.00', '0.00'],
        ['非流动负债：', '', ''],
        ['长期借款', '0.00', '0.00'],
        ['非流动负债合计', '0.00', '0.00'],
        ['负债合计', '0.00', '0.00'],
        ['所有者权益：', '', ''],
        ['实收资本', '80.00', '80.00'],
        ['未分配利润', '20.00', '0.00'],
        ['所有者权益合计', '100.00', '80.00'],
        ['负债和所有者权益总计', '100.00', '80.00'],
    ]
    is_rows = [
        ['项目', '2025年度', '2024年度'],
        ['一、营业收入', '50.00', '40.00'],
        ['减：营业成本', '30.00', '25.00'],
        ['三、营业利润', '20.00', '15.00'],
        ['四、利润总额', '20.00', '15.00'],
        ['五、净利润', '20.00', '15.00'],
    ]
    cf_rows = [
        ['项目', '2025年度', '2024年度'],
        ['一、经营活动产生的现金流量：', '', ''],
        ['销售商品、提供劳务收到的现金', '50.00', '40.00'],
        ['经营活动现金流入小计', '50.00', '40.00'],
        ['购买商品、接受劳务支付的现金', '30.00', '25.00'],
        ['经营活动现金流出小计', '30.00', '25.00'],
        ['经营活动产生的现金流量净额', '20.00', '15.00'],
        ['二、投资活动产生的现金流量：', '', ''],
        ['收回投资收到的现金', '0.00', '0.00'],
        ['投资活动现金流入小计', '0.00', '0.00'],
        ['购建固定资产、无形资产和其他长期资产支付的现金', '0.00', '0.00'],
        ['投资活动现金流出小计', '0.00', '0.00'],
        ['投资活动产生的现金流量净额', '0.00', '0.00'],
        ['三、筹资活动产生的现金流量：', '', ''],
        ['吸收投资收到的现金', '0.00', '0.00'],
        ['筹资活动现金流入小计', '0.00', '0.00'],
        ['偿还债务支付的现金', '0.00', '0.00'],
        ['筹资活动现金流出小计', '0.00', '0.00'],
        ['筹资活动产生的现金流量净额', '0.00', '0.00'],
        ['五、现金及现金等价物净增加额', '20.00', '15.00'],
        ['加：期初现金及现金等价物余额', '80.00', '65.00'],
        ['六、期末现金及现金等价物余额', '100.00', '80.00'],
    ]
    eq_rows = [
        ['一、上年年末余额', '80.00', '0.00', '80.00', '80.00', '-15.00', '65.00'],
        ['二、本年年初余额', '80.00', '0.00', '80.00', '80.00', '-15.00', '65.00'],
        ['三、本年增减变动金额', '0.00', '20.00', '20.00', '0.00', '15.00', '15.00'],
        ['（一）综合收益总额', '0.00', '20.00', '20.00', '0.00', '15.00', '15.00'],
        ['四、本年年末余额', '80.00', '20.00', '100.00', '80.00', '0.00', '80.00'],
    ]
    return [
        ('资产负债表', '单位：元', bs_rows),
        ('利润表', '单位：元', is_rows),
        ('现金流量表', '单位：元', cf_rows),
        ('所有者权益变动表', '单位：元', eq_rows),
    ]


def build_synthetic_sample(app: Path, workspace: Path, *, filename: str = '合成 示例报告.pdf',
                           misread_cash: bool = False):
    pdf_path = workspace / filename
    doc = fitz.open()
    audit_text = (
        '审计报告\n示例审字〔2026〕第001号\n'
        '我们审计了示例有限公司2025年12月31日的资产负债表，'
        '2025年度的利润表、现金流量表和所有者权益变动表。\n'
        '二〇二六年三月二十日\n'
    )
    pages = [('audit', audit_text)] + [('table', item) for item in _synthetic_statements()]
    doc.new_page().insert_text((72, 72), audit_text)
    for title, unit, rows in _synthetic_statements():
        page = doc.new_page()
        page.insert_text((72, 72), f'{title}\n{unit}\n' + '\n'.join('  '.join(r) for r in rows))
    doc.save(pdf_path)
    doc.close()

    checksum = digest(pdf_path)
    from src.mineru_client import MinerUClient
    client = MinerUClient(cache_dir=app / 'cache/mineru', offline=True)
    cache = app / 'cache/mineru' / checksum / client.options_hash
    cache.mkdir(parents=True, exist_ok=True)

    md_parts = [f'# 审计报告\n\n{audit_text}']
    content_list = [{'type': 'text', 'page_idx': 0, 'text': audit_text}]
    layout_pages = [{
        'page_idx': 0,
        'page_size': [595, 842],
        'preproc_blocks': [{'type': 'text', 'bbox': [50, 50, 500, 200],
                            'lines': [{'bbox': [50, 50, 500, 200], 'spans': [{'content': audit_text}]}]}],
    }]
    for page_idx, (title, unit, rows) in enumerate(_synthetic_statements(), start=1):
        rendered_rows = [list(r) for r in rows]
        if misread_cash and title == '现金流量表':
            rendered_rows[4][1] = '43.00'
        html = _equity_html(rendered_rows) if title == '所有者权益变动表' else _html_table(rendered_rows)
        md_parts.append(f'# {title}\n\n{unit}\n\n{html}')
        content_list.append({'type': 'text', 'page_idx': page_idx, 'text': f'{title}\n{unit}'})
        content_list.append({'type': 'table', 'page_idx': page_idx, 'table_body': html})
        layout_pages.append({
            'page_idx': page_idx,
            'page_size': [595, 842],
            'preproc_blocks': [
                {'type': 'text', 'bbox': [50, 40, 400, 90],
                 'lines': [{'bbox': [50, 40, 400, 90], 'spans': [{'content': f'{title} {unit}'}]}]},
                {'type': 'table', 'bbox': [50, 100, 540, 700], 'html': html},
            ],
        })

    (cache / 'full.md').write_text('\n\n'.join(md_parts), encoding='utf-8')
    (cache / 'content_list.json').write_text(json.dumps(content_list, ensure_ascii=False, indent=2), encoding='utf-8')
    (cache / 'layout.json').write_text(json.dumps({'pdf_info': layout_pages}, ensure_ascii=False, indent=2), encoding='utf-8')
    metadata = {
        'pdf_sha256': checksum,
        'options': client.options,
        'artifact_sha256': {
            'full.md': digest(cache / 'full.md'),
            'content_list.json': digest(cache / 'content_list.json'),
            'layout.json': digest(cache / 'layout.json'),
        },
    }
    (cache / 'metadata.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    return pdf_path


def run_acceptance(archive: Path, workspace: Path):
    with zipfile.ZipFile(archive) as bundle:
        assert all(Path(name).parts[0] == KIT and '..' not in Path(name).parts for name in bundle.namelist())
        bundle.extractall(workspace)
    distribution = workspace / KIT
    app = distribution / 'app'
    launch = distribution / 'skills/financial-report-ocr/scripts/launch.py'
    assert not (app / 'cache').exists() and not (app / 'output').exists()
    assert not (app / '.env').exists() and not (app / 'mineru-api.md').exists()
    (app / '.venv').symlink_to(ROOT / '.venv', target_is_directory=True)
    guard = workspace / '网络隔离'
    guard.mkdir()
    (guard / 'sitecustomize.py').write_text(GUARD, encoding='utf-8')
    trace = guard / 'trace.log'
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(('FINANCIAL_', 'MINERU_', 'PYTHON', 'ACCEPTANCE_'))}
    environment.update(HOME=str(workspace), XDG_CONFIG_HOME=str(workspace / 'config'),
                       PYTHONPATH=str(guard), PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1',
                       PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PIP_NO_INDEX='1',
                       ACCEPTANCE_APP=str(app), ACCEPTANCE_TRACE=str(trace))
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(app))
    from src.biff8_writer import TEMPLATE_SHA256
    from src import xls_validation
    assert Path(xls_validation.__file__).resolve().parent == app / 'src'
    template = app / '报表模板.xls'
    assert digest(template) == TEMPLATE_SHA256
    output = workspace / '正式 交付'
    jobs = app / 'output/agent/jobs'
    summary = {'archive_sha256': digest(archive), 'cwd': str(CALLER), 'calls': [], 'verified': []}

    def invoke(*args, status='ok', forbid_ocr=False):
        trace.unlink(missing_ok=True)
        result = subprocess.run([sys.executable, '-X', 'utf8', str(launch), '--no-install', *args],
                                env={**environment, 'ACCEPTANCE_NO_OCR': str(int(forbid_ocr))},
                                cwd=CALLER, capture_output=True, timeout=120)
        events = trace.read_text(encoding='utf-8').splitlines()
        assert 'runner-guard' in events and not any(event.startswith('forbidden:') for event in events), events
        assert not forbid_ocr or 'overlay-guard' in events, events
        stdout = result.stdout.decode('utf-8')
        assert stdout.strip(), (args[0], result.returncode, 'CLI 未返回 JSON')
        payload = json.loads(stdout)
        assert payload['schema'] == 'financial_ocr.agent.v1'
        assert payload['status'] == status and result.returncode == (2 if status == 'review' else 0), (
            args[0], result.returncode, payload.get('status'), (payload.get('error') or {}).get('code'))
        summary['calls'].append([args[0], status])
        return payload

    def verify_book(result):
        assert result['status'] == 'verified' and result['issues'] == []
        assert result['formula_total'] == 26 and result['summary']['all_balanced'] is True
        gate = result['gate']
        assert gate['passed'] is True and gate['template_sha256_ok'] is True and gate['blocking_diagnostics'] == 0
        job = jobs / result['job_id']
        manifest = read(job / 'manifest.json')
        for book in result['deliverables']:
            plan = read(job / 'revisions' / f"{result['revision']:04d}" / 'phase3' / book['scope'] / 'mapping_plan.json')
            for field in ('path', 'published_path'):
                path = Path(book[field])
                assert path.is_file() and digest(path) == book['sha256']
                validation = xls_validation.validate_workbook(template, path, plan)
                assert validation['formula_tokens_preserved'] is True and validation['integrity_pass'] is True
                assert validation['formula_count'] == 26 and validation['formula_mismatches'] == validation['errors'] == []
                disclosed = [item for item in validation['formula_comparisons'] if item['source_yuan'] is not None]
                assert all(Decimal(item['difference_yuan']) == 0 for item in disclosed + validation['supplement_checks'])
        summary['verified'].append({'pdf': Path(result['source_pdf']).name, 'revision': result['revision'],
                                    'equations': result['summary']['equation_count'],
                                    'workbooks': len(result['deliverables'])})
        return job, manifest

    check = invoke('check', '--no-install')
    assert check['ok'] and Path(check['app_root']) == app and check['venv']['exists']
    assert check['template']['sha256_ok'] and check['template']['formula_count'] == 26 and check['rules']['ok']
    assert check['mineru'] == {'configured': False, 'source': 'none'}
    summary['mineru'] = check['mineru']

    clean_pdf = build_synthetic_sample(app, workspace, filename='合成 正常报告.pdf', misread_cash=False)
    clean_batch = invoke('run', '--offline', '--output', relative(output), '--pdf', relative(clean_pdf), status='verified')
    verify_book(clean_batch['jobs'][0])

    misread_pdf = build_synthetic_sample(app, workspace, filename='合成 错数报告.pdf', misread_cash=True)
    blocked_batch = invoke('run', '--offline', '--output', relative(output), '--pdf', relative(misread_pdf), status='review')
    blocked = blocked_batch['jobs'][0]
    issue = next(item for item in blocked['issues'] if item['code'] == 'cash.operating_outflow_details')
    target = blocked['job_id']
    task = jobs / target
    detail = invoke('inspect', '--job', target, '--issue', issue['issue_id'])
    cell = next(row for row in detail['rows'] if row['raw_text'] == '43.00')
    assert cell['period_role'] == 'current' and cell['amount_editable']
    evidence, = invoke('render-pages', '--job', target, '--pages', str(cell['original_pdf_page_no']))['pages']
    png = Path(evidence['path'])
    assert png.is_file() and png.read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    overlay = write_request(workspace / '人工 核对.json', {'schema': 'agent_review_request_v1',
                            'edits': [{'cell_id': cell['cell_id'], 'value': '30.00'}],
                            'reason': '离线验收恢复合成样本现金流金额', 'evidence': [evidence]})
    original_snapshot = {path: digest(path) for path in (task / 'phase1').rglob('*') if path.is_file()}
    corrected = invoke('retry', '--job', target, '--base-revision', '1', '--overlay', overlay,
                       '--output', relative(output), '--offline', status='verified', forbid_ocr=True)
    verify_book(corrected)
    assert original_snapshot == {path: digest(path) for path in (task / 'phase1').rglob('*') if path.is_file()}
    ledger = read(Path(read(task / 'manifest.json')['current_ledger']))
    assert ledger['facts'][0]['review_origin'] == 'agent_visual_review'
    summary.update(network_attempts=0, workbooks=len(list(output.glob('*.xls'))), temporary_files='removed on exit')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('zip', type=Path, help='已构建的本地分发 ZIP 路径')
    args = parser.parse_args()
    if not __debug__:
        parser.error('验收需要 Python 启用断言，请移除 -O 参数')
    with tempfile.TemporaryDirectory(dir=CALLER, prefix='测试 工具包 验收 ') as directory:
        result = run_acceptance(args.zip.resolve(), Path(directory).resolve())
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
