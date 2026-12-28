"""Runs the Node tests in tests/js (skipped without Node)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="Node is not installed")
@pytest.mark.parametrize("name", ["markdown.test.js", "ui_smoke.test.js"])
def test_js(name):
    result = subprocess.run([NODE, "--test", str(ROOT / "tests" / "js" / name)], cwd=ROOT,
                            env={**os.environ, "PYTHON": sys.executable},
                            capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
