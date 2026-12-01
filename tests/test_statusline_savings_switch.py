"""Runs the Node test of TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS."""
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_statusline_savings_switch():
    out = subprocess.run(["node", str(REPO / "tests/test_statusline_savings_switch.js")],
                         capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert out.returncode == 0, out.stderr
    assert "22 savings switch scenarios passed" in out.stdout  # 2 sizes x (5 off + 6 on)
