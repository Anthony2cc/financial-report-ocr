"""Run production frontend behavior in Node VM without a browser or network."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_financial_review_frontend_contracts():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for frontend behavior tests')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, '--test', str(root / 'tests/web_review_frontend.test.cjs')],
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
