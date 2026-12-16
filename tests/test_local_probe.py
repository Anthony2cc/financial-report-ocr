"""Portable discovery cache and child cancellation without external OCR data."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import threading

import fitz
import pytest

from src import local_probe
from src.cancellation import TaskCancelled, cancellation_scope
from src.pdf_processor import inspect_pdf
from webapp.config import Settings


def language_data(tmp_path):
    folder = tmp_path / 'languages'
    folder.mkdir()
    for language in ('chi_sim', 'eng'):
        (folder / (language + '.traineddata')).write_bytes(language.encode())
    return folder


def source_pdf(tmp_path):
    path = tmp_path / 'source.pdf'
    with fitz.open() as document:
        document.new_page()
        document.save(path)
    return path


def test_probe_cache_reuses_valid_text_and_invalidates_changed_language_data(tmp_path, monkeypatch):
    folder, pdf = language_data(tmp_path), source_pdf(tmp_path)
    commands = []
    def child(command, **kwargs):
        commands.append(command)
        assert Path(command[command.index('--ocr-image') + 1]).is_file()
        return subprocess.CompletedProcess(command, 0, json.dumps(['资产负债表', '货币资金', '流动资产']).encode(), b'')
    monkeypatch.setattr(local_probe, '_run_command', child)
    cache = tmp_path / 'cache'
    with fitz.open(pdf) as doc:
        probe = local_probe.make_local_probe(pdf, cache, tessdata=folder)
        assert '资产负债表' in probe(doc[0], 1)
        assert probe(doc[0], 1) == '资产负债表\n货币资金\n流动资产'
        assert len(commands) == 1
        # A truncated previous write must be repaired, not treated as OCR text.
        entry = next(cache.rglob('page_00001.json'))
        entry.write_text('{', encoding='utf-8')
        assert '资产负债表' in probe(doc[0], 1)
        assert len(commands) == 2
        (folder / 'chi_sim.traineddata').write_bytes(b'updated-model')
        changed = local_probe.make_local_probe(pdf, cache, tessdata=folder)
        assert '资产负债表' in changed(doc[0], 1)
        assert len(commands) == 3
        assert len(list(cache.rglob('page_00001.json'))) == 2
    assert not list(cache.rglob('*.tmp'))
    assert not Path(commands[0][commands[0].index('--ocr-image') + 1]).exists()


def test_missing_language_data_fails_explicitly_without_download(tmp_path, monkeypatch):
    monkeypatch.delenv('FINANCIAL_TESSDATA_DIR', raising=False)
    monkeypatch.delenv('TESSDATA_PREFIX', raising=False)
    monkeypatch.setattr(local_probe.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not start OCR'))
    # Bundled language data may be installed on this machine. Model a package
    # without its tessdata instead of assuming the real checkout lacks it.
    monkeypatch.setattr(local_probe, '__file__', str(tmp_path / 'package' / 'local_probe.py'))
    with pytest.raises(local_probe.ProbeConfigurationError, match='重新安装包含扫描页语言数据'):
        local_probe.make_local_probe('unused.pdf')
    with pytest.raises(local_probe.ProbeConfigurationError, match='chi_sim.traineddata'):
        local_probe.make_local_probe('unused.pdf', tessdata=tmp_path)
    with pytest.raises(local_probe.ProbeConfigurationError, match='language'):
        local_probe.make_local_probe('unused.pdf', tessdata=tmp_path, language='../eng')


@pytest.mark.parametrize('cancel', [False, True])
def test_native_probe_child_is_reaped_on_timeout_or_cancellation(monkeypatch, cancel):
    original = subprocess.Popen
    children = []
    event = threading.Event()
    def spawn(*args, **kwargs):
        process = original(*args, **kwargs)
        children.append(process)
        if cancel:
            event.set()
        return process
    monkeypatch.setattr(local_probe.subprocess, 'Popen', spawn)
    with cancellation_scope(event):
        with pytest.raises(TaskCancelled if cancel else RuntimeError):
            local_probe._run_command([sys.executable, '-c', 'import time; time.sleep(30)'], timeout=.2)
    assert len(children) == 1 and children[0].poll() is not None


def test_native_text_skips_probe_and_cancel_cannot_be_swallowed_as_ocr_warning(tmp_path):
    pdf = tmp_path / 'mixed.pdf'
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((30, 30), 'Annual financial statement report with sufficient extractable text for discovery.')
        doc.new_page()
        doc.save(pdf)
    pages = []
    def probe(page, number):
        pages.append(number)
        return '资产负债表\n货币资金\n流动资产'
    inspection = inspect_pdf(pdf, probe)
    assert pages == [2] and inspection.text_page_count == 1
    def cancel(page, number):
        raise TaskCancelled()
    with pytest.raises(TaskCancelled):
        inspect_pdf(pdf, cancel)


def test_probe_configuration_preserves_explicit_legacy_selection(monkeypatch):
    parser = argparse.ArgumentParser()
    local_probe.add_probe_arguments(parser)
    assert parser.parse_args([]).local_probe == 'tesseract'
    assert parser.parse_args(['--local-probe', 'none']).local_probe == 'none'
    assert parser.parse_args(['--vision-probe']).local_probe == 'vision'
    assert parser.parse_args(['--local-probe', 'tesseract']).local_probe == 'tesseract'
    for backend in ('none', 'tesseract', 'vision'):
        for arguments in (['--local-probe', backend, '--vision-probe'],
                          ['--vision-probe', '--local-probe', backend]):
            with pytest.raises(SystemExit):
                parser.parse_args(arguments)
    monkeypatch.setenv('FINANCIAL_VISION_PROBE', '1')
    monkeypatch.delenv('FINANCIAL_LOCAL_PROBE', raising=False)
    assert Settings.from_env().probe_backend == 'vision'
    monkeypatch.setenv('FINANCIAL_LOCAL_PROBE', 'none')
    assert Settings.from_env().probe_backend == 'none'
    monkeypatch.setenv('FINANCIAL_LOCAL_PROBE', 'unknown')
    with pytest.raises(ValueError):
        Settings.from_env()


def test_rule_removal_preserves_short_glyph_strokes_and_source_pixels():
    width, height = 300, 400
    pixels = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, width, height), False)
    pixels.clear_with(255)
    # A dense rule is removable; a short character stroke is not.
    for x in range(20, 280):
        pixels.set_pixel(x, 40, (0, 0, 0))
    for y in range(70, 360):
        pixels.set_pixel(270, y, (0, 0, 0))
    for x in range(80, 90):
        pixels.set_pixel(x, 100, (0, 0, 0))
    source = pixels.samples
    cleaned = local_probe._without_long_rules(pixels)
    assert pixels.samples == source
    assert cleaned.pixel(150, 40) == (255, 255, 255)
    assert cleaned.pixel(270, 200) == (255, 255, 255)
    assert cleaned.pixel(85, 100) == (0, 0, 0)


def test_direction_retry_requires_title_plus_evidence_and_caches_selected_result(tmp_path, monkeypatch):
    folder, pdf = language_data(tmp_path), source_pdf(tmp_path)
    replies = [['资产负债表'], ['合并资产负债表', '货币资金', '流动资产']]
    rotations, calls = [], []
    monkeypatch.setattr(local_probe, '_probe_skew', lambda page, angle, **kwargs: rotations.append(angle) or 0)
    def child(command, **kwargs):
        calls.append(kwargs['timeout'])
        return subprocess.CompletedProcess(command, 0, json.dumps(replies[len(calls) - 1]).encode(), b'')
    monkeypatch.setattr(local_probe, '_run_command', child)
    with fitz.open(pdf) as doc:
        probe = local_probe.make_local_probe(pdf, tmp_path/'cache', tessdata=folder)
        assert probe(doc[0], 1) == '\n'.join(replies[1])
        assert probe(doc[0], 1) == '\n'.join(replies[1])
    assert rotations == [0, 90] and 0 < calls[1] <= calls[0] <= 45


def test_discovery_score_retains_spaced_titles_without_inventing_table_evidence():
    assert local_probe._discovery_score(['利', '润', '表'])[0] == 0
    assert local_probe._discovery_score(['利', '润', '表', '营业收入', '营业利润'])[0] == 1
    assert not local_probe._readable_narrative(['引目国下四和区芭'] * 40)
    assert local_probe._readable_narrative(['本公司年度财务报告根据企业会计政策编制。'] * 15)


def test_equity_heading_accepts_ocr_brackets_but_still_requires_full_title():
    from src.pdf_processor import _title_hits
    assert any(kind == 'equity_changes' for kind, _ in _title_hits('所有者权益〈股东权益)变动表'))
    assert not _title_hits('所有者权益〈股东权益)')


def test_timeout_during_orientation_search_never_publishes_partial_cache(tmp_path, monkeypatch):
    folder, pdf = language_data(tmp_path), source_pdf(tmp_path)
    rotations = []
    def skew(page, angle, **kwargs):
        rotations.append(angle)
        if angle:
            raise RuntimeError('Local page probe timed out.')
        return 0
    monkeypatch.setattr(local_probe, '_probe_skew', skew)
    monkeypatch.setattr(local_probe, '_run_command', lambda command, **kwargs:
                        subprocess.CompletedProcess(command, 0, b'["incomplete"]', b''))
    cache = tmp_path/'cache'
    with fitz.open(pdf) as doc:
        probe = local_probe.make_local_probe(pdf, cache, tessdata=folder)
        with pytest.raises(RuntimeError, match='timed out'):
            probe(doc[0], 1)
    assert rotations == [0, 90] and not list(cache.rglob('page_*.json'))
