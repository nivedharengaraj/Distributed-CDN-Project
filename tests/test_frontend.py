"""Optional Node checks use only built-ins; no browser or npm dependencies."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_frontend_behavior():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Optional frontend behavior checks need Node.js 18+; run node --test tests/test_frontend.cjs")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_suffix(".cjs"))],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
