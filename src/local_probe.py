"""Local page discovery; OCR probe text never substitutes financial amounts.

The portable backend uses the Tesseract engine already included in PyMuPDF and
explicit local traineddata. The legacy Vision backend remains an opt-in macOS
adapter with its existing cache format.
"""
from __future__ import annotations

from pathlib import Path
import argparse
import hashlib
import json
import math
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable

import fitz
if __package__ in (None, ''):
    # The bounded OCR child runs this installed module by absolute filename,
    # independent of the user's current working directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.mineru_client import file_sha256
from src.pymupdf_lock import open_document, pymupdf_locked
from src.cancellation import check_cancelled


class ProbeConfigurationError(RuntimeError):
    pass


def add_probe_arguments(parser):
    group = parser.add_mutually_exclusive_group()
    # Keep the shared-destination default on the flag action: argparse otherwise
    # treats an explicit value equal to --local-probe's default as "not seen"
    # and fails to reject --local-probe tesseract together with --vision-probe.
    group.add_argument('--local-probe', choices=('none', 'tesseract', 'vision'), default=argparse.SUPPRESS,
                       help='兼容旧命令行参数；未提供主表页码时整本 PDF 直接交给 MinerU')
    group.add_argument('--vision-probe', action='store_const', const='vision', dest='local_probe', default='tesseract',
                       help='兼容旧参数，保留配置值但不触发本地逐页扫描')
    parser.add_argument('--tessdata', type=Path, help='兼容旧参数，不参与页码选择')
    parser.add_argument('--probe-language', default='chi_sim+eng', help='兼容旧参数，不参与页码选择')
    parser.add_argument('--probe-timeout', type=float, default=45, help='兼容旧参数，不参与页码选择')


def _stop_command_tree(process):
    """Stop descendants as well as the OCR/Swift driver, with bounded waits."""
    if os.name == 'posix':
        def signal_group(kind):
            try:
                os.killpg(process.pid, kind)
            except ProcessLookupError:
                pass
        signal_group(signal.SIGTERM)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        finally:
            # The driver may have exited before a compiler child that ignores
            # SIGTERM. Its original process group still identifies that child.
            signal_group(signal.SIGKILL)
    elif os.name == 'nt':
        # taskkill is a Windows system command; a list of arguments avoids shell
        # interpretation. Kill the tree before killing the root process.
        try:
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=2)


def _run_command(command, *, timeout):
    """Bound native OCR/compilation and reap its process tree before returning."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ProbeConfigurationError('Local probe timeout must be finite and positive.')
    check_cancelled()
    options = {'start_new_session': True} if os.name == 'posix' else {}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
    # File-backed output avoids a hang when a compiler child inherits its
    # parent's stdout pipe and the direct parent exits before that child.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr, **options)
        deadline = time.monotonic() + timeout
        try:
            while True:
                check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError('Local page probe timed out.')
                try:
                    process.wait(timeout=min(.2, remaining))
                    check_cancelled()
                    stdout.seek(0); stderr.seek(0)
                    return subprocess.CompletedProcess(command, process.returncode, stdout.read(), stderr.read())
                except subprocess.TimeoutExpired:
                    continue
        finally:
            # Also remove descendants left by an already-exited POSIX driver.
            if os.name == 'posix' or process.poll() is None:
                _stop_command_tree(process)


def _read_lines(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, list) and all(isinstance(x, str) for x in value) else None
    except (OSError, ValueError):
        return None


def _write_lines(path, lines):
    check_cancelled()
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', suffix='.tmp',
                                      dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(lines, stream, ensure_ascii=False)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _tessdata_directory(value, language):
    configured = value or os.getenv('FINANCIAL_TESSDATA_DIR') or os.getenv('TESSDATA_PREFIX')
    # Keep the OCR data architecture-neutral and beside this module so source
    # checkouts and installed wheels behave the same without runtime downloads.
    folder = (Path(configured).expanduser().resolve() if configured
              else Path(__file__).resolve().with_name('tessdata'))
    names = language.split('+')
    if not names or any(not re.fullmatch(r'[A-Za-z0-9_-]+', name) for name in names):
        raise ProbeConfigurationError('OCR language must contain language names separated by +.')
    missing = [name + '.traineddata' for name in names if not (folder/(name + '.traineddata')).is_file()]
    if missing:
        bundled = not (value or os.getenv('FINANCIAL_TESSDATA_DIR') or os.getenv('TESSDATA_PREFIX'))
        hint = '；请检查 FINANCIAL_TESSDATA_DIR' if not bundled else '；请重新安装包含扫描页语言数据的程序包'
        raise ProbeConfigurationError('本地 OCR 语言数据缺失：' + ', '.join(missing) + hint + '。')
    return folder, {name: file_sha256(folder/(name + '.traineddata')) for name in names}


def make_local_probe(pdf_path: Path | str, cache_dir: Path | str = 'cache/probe',
                     progress: Callable[[str], None] | None = None, *, backend='tesseract',
                     language='chi_sim+eng', tessdata=None, timeout=45):
    """Create a platform-neutral, cached page-text callback without downloads."""
    if backend == 'vision':
        return make_vision_probe(pdf_path, cache_dir=cache_dir, progress=progress, timeout=timeout)
    if backend != 'tesseract':
        raise ProbeConfigurationError('Unknown local probe backend: ' + str(backend))
    if not math.isfinite(timeout) or timeout <= 0:
        raise ProbeConfigurationError('Local probe timeout must be finite and positive.')
    folder, data_hashes = _tessdata_directory(tessdata, language)
    policy = {'backend': 'pymupdf-tesseract', 'version': 5, 'pymupdf': fitz.VersionBind,
              'language': language, 'traineddata_sha256': data_hashes,
              'render_scale': 300 / 72, 'max_pixels': 4096,
              'orientations': [0, 90, 270, 180], 'table_lines': 'red-long-runs-v1',
              'skew': 'ruled-grid-squared-2deg-quarter-step-v1',
              'title_regions': 'original-144dpi-header-center-108dpi-full-v2'}
    fingerprint = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()[:20]
    cache = Path(cache_dir) / 'tesseract' / fingerprint / file_sha256(pdf_path)
    cache.mkdir(parents=True, exist_ok=True)
    def probe(page: fitz.Page, physical_page_no: int) -> str:
        check_cancelled()
        destination = cache / f'page_{physical_page_no:05d}.json'
        lines = _read_lines(destination)
        if lines is not None:
            if progress:
                progress(f'物理第 {physical_page_no} 页：复用本地页码探测缓存')
            return '\n'.join(lines)
        if progress:
            progress(f'正在本地探测原 PDF 物理第 {physical_page_no} 页')
        with tempfile.TemporaryDirectory(prefix='financial-probe-') as temporary:
            image = Path(temporary) / 'page.png'
            title_image = Path(temporary) / 'title.png'
            overview_image = Path(temporary) / 'overview.png'
            scale = min(300 / 72, 4096 / max(page.rect.width, page.rect.height))
            deadline = time.monotonic() + timeout
            best_score, lines = (-1, -1, -1, -1), []
            for angle in (0, 90, 270, 180):
                check_cancelled()
                correction = _probe_skew(page, angle, deadline=deadline)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError('Local page probe timed out.')
                pixels = page.get_pixmap(matrix=fitz.Matrix(scale, scale).prerotate(angle + correction),
                                         colorspace=fitz.csRGB, alpha=False)
                pixels.set_dpi(round(72 * scale), round(72 * scale))
                pixels.save(image)
                # Title shapes can deteriorate at a higher DPI or after deskew.
                # Keep independent original-angle header evidence at 144 DPI.
                title_scale = min(2, 2400 / max(page.rect.width, page.rect.height))
                title_pixels = page.get_pixmap(matrix=fitz.Matrix(title_scale, title_scale).prerotate(angle),
                                               colorspace=fitz.csRGB, alpha=False)
                title_pixels.set_dpi(round(72 * title_scale), round(72 * title_scale))
                title_pixels.save(title_image)
                overview_scale = min(1.5, 1600 / max(page.rect.width, page.rect.height))
                overview = page.get_pixmap(matrix=fitz.Matrix(overview_scale, overview_scale).prerotate(angle),
                                          colorspace=fitz.csRGB, alpha=False)
                overview.set_dpi(round(72 * overview_scale), round(72 * overview_scale))
                overview.save(overview_image)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError('Local page probe timed out.')
                result = _run_command([sys.executable, str(Path(__file__).resolve()), '--ocr-image',
                    str(image), '--title-image', str(title_image), '--overview-image', str(overview_image), '--tessdata', str(folder),
                    '--language', language], timeout=remaining)
                if result.returncode:
                    raise RuntimeError('本地 Tesseract 探测失败；请确认 PyMuPDF OCR 支持与语言数据有效。')
                candidate = json.loads(result.stdout)
                if not isinstance(candidate, list) or not all(isinstance(x, str) for x in candidate):
                    raise RuntimeError('Local page probe returned malformed text.')
                score = _discovery_score(candidate)
                if score > best_score:
                    best_score, lines = score, candidate
                # Clear table evidence needs no additional orientation. A
                # readable narrative page also should not pay for four OCRs.
                if score[0] or (not score[1] and _readable_narrative(candidate)):
                    break
            _write_lines(destination, lines)
            return '\n'.join(lines)
    return probe


def make_vision_probe(pdf_path: Path | str, cache_dir: Path | str = 'cache/probe',
                      progress: Callable[[str], None] | None = None, *, timeout=45):
    """Legacy explicitly selected macOS backend, preserving old cache entries."""
    if platform.system() != 'Darwin':
        raise ProbeConfigurationError('Vision 页码探测仅支持 macOS；请使用 tesseract 后端或手工页码。')
    if not math.isfinite(timeout) or timeout <= 0:
        raise ProbeConfigurationError('Local probe timeout must be finite and positive.')
    cache_root = Path(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)
    binary = cache_root / 'vision_probe'
    swift = Path(__file__).resolve().with_name('vision_probe.swift')
    if not binary.exists() or binary.stat().st_mtime < swift.stat().st_mtime:
        result = _run_command(['xcrun', 'swiftc', str(swift), '-o', str(binary)], timeout=120)
        if result.returncode:
            raise ProbeConfigurationError('Cannot compile optional macOS Vision probe; use tesseract or supply page configuration.')
    folder = cache_root / file_sha256(pdf_path)
    folder.mkdir(parents=True, exist_ok=True)
    def probe(page: fitz.Page, physical_page_no: int) -> str:
        check_cancelled()
        destination = folder / f'page_{physical_page_no:05d}.json'
        lines = _read_lines(destination)
        if lines is not None:
            if progress:
                progress(f'物理第 {physical_page_no} 页：复用本地页码探测缓存')
            return '\n'.join(lines)
        if progress:
            progress(f'正在本地探测原 PDF 物理第 {physical_page_no} 页')
        with tempfile.TemporaryDirectory(prefix='financial-probe-') as temporary:
            image = Path(temporary) / 'page.png'
            scale = min(1.5, 1600 / max(page.rect.width, page.rect.height))
            page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).save(image)
            result = _run_command([str(binary.resolve()), str(image)], timeout=timeout)
            if result.returncode:
                raise RuntimeError('Optional local page probe failed.')
            lines = json.loads(result.stdout)
            if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
                raise RuntimeError('Local page probe returned malformed text.')
            _write_lines(destination, lines)
            return '\n'.join(lines)
    return probe


def _probe_skew(page, orientation, *, deadline=None):
    """Use long ruled lines to select a small correction, without doing OCR."""
    scale = min(1.5, 1600 / max(page.rect.width, page.rect.height))
    scores = {}
    for step in range(-8, 9):
        check_cancelled()
        if deadline is not None and time.monotonic() >= deadline:
            raise RuntimeError('Local page probe timed out.')
        pixels = page.get_pixmap(matrix=fitz.Matrix(scale, scale).prerotate(orientation + step / 4),
                                colorspace=fitz.csRGB, alpha=False)
        width = pixels.width
        dark = pixels.samples[0::3].translate(bytes(1 if value < 175 else 0 for value in range(256)))
        pattern = re.compile(b'\x01{%d,}' % max(30, int(width * .15)))
        # Squaring rewards a continuous line over many fragmented runs, which
        # avoids antialiasing making a slightly tilted rule look equally strong.
        scores[step] = sum((match.end() - match.start()) ** 2 for y in range(pixels.height)
                          for match in pattern.finditer(dark[y * width:(y + 1) * width]))
    best = max(scores, key=lambda step: (scores[step], -abs(step)))
    return best / 4 if scores[best] > max(500 ** 2, scores[0] * 1.3) else 0


def _discovery_score(lines):
    from src.pdf_processor import _title_hits, _table_evidence, ROW_MARKERS, _compact
    text = '\n'.join(lines)
    kinds = {kind for kind, _ in _title_hits(text)}
    confirmed = sum(_table_evidence(text, kind) for kind in kinds)
    compact = _compact(text)
    markers = sum(marker in compact for marker in {m for rows in ROW_MARKERS.values() for m in rows})
    return confirmed, len(kinds), markers, len(re.findall(r'[\u3400-\u9fff]', text))


def _readable_narrative(lines):
    # A sideways grid can hallucinate hundreds of isolated Chinese characters.
    # Character count alone must not stop searching for its upright direction.
    compact = re.sub(r'\s+', '', '\n'.join(lines))
    words = ('公司', '年度', '财务', '报告', '会计', '根据', '情况', '以及', '本期', '企业', '主要', '业务')
    return len(re.findall(r'[\u3400-\u9fff]', compact)) >= 180 and sum(word in compact for word in words) >= 3


@pymupdf_locked
def _without_long_rules(pixels):
    """Discovery-only red dropout and removal of long, dark grid strokes.

    Keep glyphs in grayscale and leave source files untouched. All work uses
    PyMuPDF plus byte operations so no image toolkit/native OCR binding is added.
    """
    width, height = pixels.width, pixels.height
    red = pixels.samples[0::pixels.n]
    dark = red.translate(bytes(1 if value < 175 else 0 for value in range(256)))
    cleaned = bytearray(red)
    removed = False
    for y in range(height):
        row = dark[y * width:(y + 1) * width]
        for match in re.finditer(b'\x01{%d,}' % max(60, int(width * .15)), row):
            removed = True
            left, right = match.span()
            for yy in range(max(0, y - 2), min(height, y + 3)):
                cleaned[yy * width + left:yy * width + right] = b'\xff' * (right - left)
    for x in range(width):
        for match in re.finditer(b'\x01{%d,}' % max(60, int(height * .15)), dark[x::width]):
            removed = True
            top, bottom = match.span()
            for xx in range(max(0, x - 2), min(width, x + 3)):
                cleaned[top * width + xx:bottom * width + xx:width] = b'\xff' * (bottom - top)
    if not removed:
        return None
    gray = fitz.Pixmap(fitz.csGRAY, width, height, bytes(cleaned), False)
    result = fitz.Pixmap(fitz.csRGB, gray)
    result.set_dpi(pixels.xres, pixels.yres)
    return result


@pymupdf_locked
def _ocr_lines(pixels, language, tessdata):
    data = pixels.pdfocr_tobytes(language=language, tessdata=tessdata)
    with open_document('pdf', data) as document:
        # Keep Tesseract's reading order. Coordinate sorting can interleave a
        # spaced title (利 / 润 / 表) with the date or company stamp below it.
        return document[0].get_text('text', sort=False).splitlines()


@pymupdf_locked
def _ocr_image_main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--ocr-image', required=True)
    parser.add_argument('--tessdata', required=True)
    parser.add_argument('--language', required=True)
    parser.add_argument('--title-image')
    parser.add_argument('--overview-image')
    args = parser.parse_args()
    pixels = fitz.Pixmap(args.ocr_image)
    lines = _ocr_lines(pixels, args.language, args.tessdata)
    if not _discovery_score(lines)[0]:
        cleaned = _without_long_rules(pixels)
        if cleaned is not None:
            lines += _ocr_lines(cleaned, args.language, args.tessdata)
    if args.title_image and not _discovery_score(lines)[0]:
        original = fitz.Pixmap(args.title_image)
        for left, right, bottom in ((0, 1, .18), (.3, .7, .18), (0, 1, .25)):
            clip = fitz.IRect(int(original.width * left), 0, int(original.width * right),
                             int(original.height * bottom))
            header = fitz.Pixmap(fitz.csRGB, clip, False)
            header.copy(original, clip)
            header.set_dpi(original.xres, original.yres)
            # Chinese headings need no English fallback competing for glyphs.
            lines += _ocr_lines(header, args.language.split('+')[0], args.tessdata)
            if _discovery_score(lines)[0]:
                break
    if args.overview_image and not _discovery_score(lines)[0]:
        lines += _ocr_lines(fitz.Pixmap(args.overview_image), args.language.split('+')[0], args.tessdata)
    sys.stdout.buffer.write(json.dumps(lines, ensure_ascii=False).encode('utf-8'))


if __name__ == '__main__':
    _ocr_image_main()
