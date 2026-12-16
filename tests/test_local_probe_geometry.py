"""Synthetic ruled pages exercise discovery geometry without OCR models."""
import hashlib
import math

import fitz
import pytest

from src.local_probe import _probe_skew, _without_long_rules


def synthetic_page(path, angle=0, *, grid=True, rotation=0):
    radians = math.radians(angle)
    cosine, sine = math.cos(radians), math.sin(radians)

    def point(x, y):
        x, y = x - 300, y - 400
        return fitz.Point(300 + x * cosine - y * sine,
                          400 + x * sine + y * cosine)

    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        if grid:
            for y in range(120, 701, 29):
                page.draw_line(point(80, y), point(520, y), width=1, color=(0, 0, 0))
            for x in (80, 250, 340, 430, 520):
                page.draw_line(point(x, 120), point(x, 700), width=1, color=(0, 0, 0))
        else:
            # Irregular short strokes resemble characters, not a long grid.
            for row in range(20):
                for column in range(8):
                    x, y = 70 + 55 * column, 100 + 25 * row
                    page.draw_line(point(x, y), point(x + 8, y + 3), width=.7)
                    page.draw_line(point(x + 2, y - 4), point(x + 2, y + 6), width=.7)
            page.insert_text((70, 660), 'A narrative page has no table grid.', fontsize=11)
        page.set_rotation(rotation)
        document.save(path)


@pytest.mark.parametrize('angle,orientation', [(0, 0), (1.0, 0), (-1, 0), (1.75, 0),
                                               (-1.75, 0), (.75, 90)])
def test_grid_skew_correction_opposes_scan_tilt_without_mutating_source(tmp_path, angle, orientation):
    path = tmp_path / 'synthetic-grid.pdf'
    synthetic_page(path, angle)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with fitz.open(path) as document:
        page = document[0]
        original_rotation, original_rect = page.rotation, fitz.Rect(page.rect)
        correction = _probe_skew(page, orientation)
        assert correction == pytest.approx(-angle, abs=.25)
        assert page.rotation == original_rotation
        assert page.rect == original_rect
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.parametrize('rotation', [0, 90])
def test_short_glyph_strokes_do_not_trigger_skew_on_non_table_page(tmp_path, rotation):
    path = tmp_path / 'narrative.pdf'
    synthetic_page(path, 1.25, grid=False, rotation=rotation)
    with fitz.open(path) as document:
        for orientation in (0, 90):
            assert _probe_skew(document[0], orientation) == 0
        assert document[0].rotation == rotation


def test_corrected_grid_removal_operates_on_render_only(tmp_path):
    path = tmp_path / 'tilted.pdf'
    synthetic_page(path, 1)
    before = path.read_bytes()
    with fitz.open(path) as document:
        page = document[0]
        correction = _probe_skew(page, 0)
        pixels = page.get_pixmap(matrix=fitz.Matrix(2, 2).prerotate(correction),
                                 colorspace=fitz.csRGB, alpha=False)
        original_pixels = pixels.samples
        cleaned = _without_long_rules(pixels)
        assert cleaned is not None
        dark_before = sum(value < 175 for value in original_pixels[::3])
        dark_after = sum(value < 175 for value in cleaned.samples[::3])
        assert dark_after < dark_before * .25
        assert pixels.samples == original_pixels
        assert page.rotation == 0
    assert path.read_bytes() == before
