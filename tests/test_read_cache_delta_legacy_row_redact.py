"""Delta mode must not diff against a legacy cached row that holds a raw secret.

Rows written by an older version (or before a custom redaction pattern was
added) can hold a credential verbatim. The delta guard only looked for an
existing redaction marker, so a removed/context line carrying that secret was
served in the diff. Now the old row is re-redacted on read and any change
sends the host to a full read instead.

Secrets are assembled at runtime (push protection scans test files).
Run: python3 -m pytest tests/test_read_cache_delta_legacy_row_redact.py -v
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from test_delta_reread_after_external_change import _bump, _make, _read

SECRET = "ghp_" + "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4G5h6J7k8"


def _plant_raw_line(tmp_path: Path, line: str) -> int:
    planted = 0
    for db in tmp_path.rglob("*.db"):
        conn = sqlite3.connect(str(db))
        try:
            for (path, content) in conn.execute("SELECT file_path, content FROM cached_content").fetchall():
                lines = content.splitlines(keepends=True)
                lines[100] = line
                conn.execute("UPDATE cached_content SET content=? WHERE file_path=?", ("".join(lines), path))
                planted += 1
            conn.commit()
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return planted


def test_legacy_raw_cached_row_never_reaches_the_diff(tmp_path):
    f, lines = _make(tmp_path)
    assert _read(tmp_path, f, 1).get("permissionDecision") != "deny"
    assert _plant_raw_line(tmp_path, f"    token = '{SECRET}'\n") == 1
    lines[101] = "    value_25 = 'changed by sed'\n"
    _bump(f, "".join(lines))
    out = _read(tmp_path, f, 2)
    assert SECRET[4:16] not in str(out), out


def test_clean_cached_row_still_gets_a_delta(tmp_path):
    f, lines = _make(tmp_path)
    _read(tmp_path, f, 1)
    lines[101] = "    value_25 = 'changed by sed'\n"
    _bump(f, "".join(lines))
    out = _read(tmp_path, f, 2)
    assert out.get("permissionDecision") == "deny"
    assert "changed by sed" in out.get("additionalContext", "")
