"""Replay registered PDFs offline into a fresh directory, without manual overlays."""
import argparse
from decimal import Decimal
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from unittest.mock import patch

from scripts.regression_reports import run_batch
from src.mineru_client import MinerUClient
from src.xls_validation import validate_workbook


def run(data, destination):
    data, destination = Path(data).resolve(), Path(destination).resolve()
    if destination == data or data in destination.parents:
        raise ValueError('Regression output must be outside the live WebUI data directory')
    destination.mkdir(parents=True, exist_ok=False)
    with sqlite3.connect(data.joinpath('tasks.sqlite3').as_uri() + '?mode=ro', uri=True) as connection:
        jobs = {identifier: (filename, json.loads(config)) for identifier, filename, config in
                connection.execute('SELECT id, filename, config FROM jobs')}
    attempts, results = [], []

    def forbid(*args, **kwargs):
        attempts.append('network_request')
        raise AssertionError('Offline regression forbids network requests')

    with patch.object(MinerUClient, '_request', side_effect=forbid), patch(
            'requests.sessions.Session.request', side_effect=forbid):
        for job in sorted(data.joinpath('jobs').iterdir()):
            pdf = job / 'source.pdf'
            if not pdf.is_file():
                continue
            filename, config = jobs[job.name]
            with tempfile.TemporaryDirectory(prefix='financial-ocr-cache-') as cache:
                shutil.copytree(job / 'cache/mineru', cache, dirs_exist_ok=True)
                batch = run_batch([pdf], destination / job.name,
                                  {str(pdf): config.get('page_config', {})},
                                  cache_dir=cache, offline=True, local_probe='none')
            item = batch['reports'][0]
            validations = []
            for book in item['workbooks']:
                workbook = Path(book['path'])
                plan = json.loads((workbook.parent / 'mapping_plan.json').read_text())
                validation = validate_workbook(Path('报表模板.xls'), workbook, plan)
                (workbook.parent / 'independent_validation.json').write_text(
                    json.dumps(validation, ensure_ascii=False, indent=2))
                comparisons = validation['formula_comparisons'] + validation['supplement_checks']
                zero_differences = all(Decimal(row['difference_yuan']) == 0 for row in comparisons
                                       if row.get('difference_yuan') is not None)
                validations.append({'scope': book['scope'], 'formula_count': validation['formula_count'],
                                    'integrity_pass': validation['integrity_pass'],
                                    'zero_differences': zero_differences,
                                    'valid': validation['integrity_pass'] and zero_differences
                                    and validation['formula_count'] == 26
                                    and not validation['formula_mismatches'] and not validation['errors']})
            cache_hit = item.get('phase1_summary', {}).get('mineru_cache_hit') is True
            result = {'id': job.name, 'filename': filename, 'status': item['status'],
                      'all_balanced': item.get('phase2_summary', {}).get('all_balanced'),
                      'cache_hit': cache_hit, 'workbooks': validations,
                      'blockers': item.get('blockers', []), 'error': item.get('error')}
            result['passed'] = (item['status'] == 'passed' and result['all_balanced'] is True
                                and cache_hit and bool(validations) and all(v['valid'] for v in validations))
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
    summary = {'offline': True, 'manual_overlays_applied': False,
               'network_request_attempts': attempts, 'reports': results,
               'passed': bool(results) and not attempts and all(item['passed'] for item in results)}
    (destination / 'acceptance.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', type=Path, default=Path('output/webui'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(0 if run(args.data, args.output)['passed'] else 1)


if __name__ == '__main__':
    main()
