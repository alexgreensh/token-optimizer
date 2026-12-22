"""Tests for live (non-oracle) savings accounting + PreToolUse re-read steer default OFF.

Every live per-user savings path that sizes removed or archived content
(archives, read dedupe, compression, lever_savings/attachment_guard/postcompact)
must use the shared host-billed sizer and NEVER credit base64 image/PDF text
as saved tokens.

Also verifies the re-read guide defaults:
  - Restore-time range hints (Layer 1, zero extra turns): default ON.
  - PreToolUse steer (Layer 2, can cost an extra turn): default OFF, opt-in.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sqlite3
import struct
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SKILL_SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SKILL_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SKILL_SCRIPTS))

import attachment_guard as ag  # noqa: E402
import big_noncode_read as bnr  # noqa: E402
import carry_block_shrink as cbs  # noqa: E402
import carry_result_shrink as crs  # noqa: E402
import compression_log as clog  # noqa: E402
import postcompact_reread as prr  # noqa: E402
import postcompact_restore as pcr  # noqa: E402
import read_cache as rc  # noqa: E402
from _measure import mcp_archive_tripwire as tripwire  # noqa: E402


def _make_fake_png_b64(width: int = 800, height: int = 600, raw_bytes: int = 120_000) -> str:
    """Synthetic 800x600 PNG (~160,000 base64 chars -> ~48,485 bogus tokens vs 640 real pixel tokens)."""
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_chunk = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    sig = b"\x89PNG\r\n\x1a\n"
    pad_len = max(0, raw_bytes - len(sig) - len(ihdr_chunk))
    return base64.b64encode(sig + ihdr_chunk + (b"\x5a" * pad_len)).decode("ascii")


def test_mcp_archive_tripwire_never_credits_base64_image_text() -> None:
    """MCP replacement_for must not credit 160K base64 image chars as ~48K saved tokens."""
    png_b64 = _make_fake_png_b64(800, 600, 120_000)
    payload = json.dumps({"status": "ok", "image/png": png_b64})
    res = tripwire.replacement_for(payload, "key_img_1", "sess-img-1", "claude", False, lambda _t, _i: False)
    if res is not None:
        _, saved = res
        assert saved < 2_000, f"mcp_archive_tripwire credited {saved} bogus base64 tokens"


def test_big_noncode_read_never_credits_base64_image_text(tmp_path: Path) -> None:
    """big_noncode_read preview must size embedded base64 PNG at host-billed tokens, not char length."""
    png_b64 = _make_fake_png_b64(800, 600, 52_000)
    doc = {
        "name": "synthetic_report",
        "items": [{"id": i, "label": f"row_{i}"} for i in range(20)],
        "image/png": png_b64,
    }
    raw = json.dumps(doc)
    assert len(raw) >= bnr.JSON_DATA_MIN_BYTES
    f = tmp_path / "dump.json"
    f.write_text(raw, encoding="utf-8")

    res = bnr.build_big_noncode_preview(str(f), raw, kind="json_data", archive_key=None)
    if res is not None:
        assert res["orig_tokens"] < 3_000, f"big_noncode_read inflated orig_tokens={res['orig_tokens']}"


def test_compression_log_never_credits_base64_image_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """compression_log.log_compression_event must size base64-in-text via host-billed sizer."""
    png_b64 = _make_fake_png_b64(800, 600, 120_000)
    db = tmp_path / "trends.db"
    monkeypatch.setattr(clog, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(clog, "TRENDS_DB", db)

    orig = f"Rendered chart:\ndata:image/png;base64,{png_b64}\nDone.\n"
    comp = "Rendered chart: [archived]\nDone.\n"
    clog.log_compression_event(
        feature="bash_compress_pipeline",
        original_text=orig,
        compressed_text=comp,
        session_id="11111111-1111-1111-1111-111111111111",
        command_pattern="render_chart",
        tier="measured",
        verified=True,
    )
    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT original_tokens, compressed_tokens FROM compression_events").fetchone()
    conn.close()
    assert row is not None
    assert row[0] < 2_000, f"compression_log credited base64 as original_tokens={row[0]}"


def test_carry_shrink_estimators_never_credit_base64_image_text() -> None:
    """carry_result_shrink / carry_block_shrink (feeding lever_savings) must not size base64 by length."""
    png_b64 = _make_fake_png_b64(800, 600, 120_000)
    text = f"line 1\ndata:image/png;base64,{png_b64}\nline 3\n"
    assert crs._est_tokens(text) < 2_000, f"carry_result_shrink inflated tokens to {crs._est_tokens(text)}"
    assert cbs._est_tokens(text) < 2_000 if hasattr(cbs, "_est_tokens") else True


def test_attachment_guard_never_credits_base64_image_text(tmp_path: Path) -> None:
    """attachment_guard.scan_transcript must not inflate repeat_tokens with base64 image payloads."""
    png_b64 = _make_fake_png_b64(800, 600, 120_000)
    tp = tmp_path / "sess_att.jsonl"
    att_row = {
        "type": "attachment",
        "timestamp": "2026-12-20T10:00:01Z",
        "attachment": {
            "type": "file",
            "file_path": "/synthetic/img.png",
            "content": [
                {"type": "text", "text": "Repeated screenshot attachment"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
            ],
        },
    }
    asst_row = {
        "type": "assistant",
        "timestamp": "2026-12-20T10:00:02Z",
        "message": {
            "model": "claude-sonnet-4-6",
            "usage": {"input_tokens": 100, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 1000, "output_tokens": 50},
        },
    }
    rows = [att_row, asst_row, att_row, asst_row, att_row, asst_row, att_row, asst_row]
    tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    snap = tmp_path / "snap"
    rec = ag.scan_transcript(tp, session_id="sess-att-media-1", snapshot_dir=snap)
    assert rec is not None
    # 3 repeats * ~650 real tokens = ~1950 tokens (NEVER 3 * 48,485 = 145,455 tokens!)
    assert rec["repeat_tokens"] < 6_000, f"attachment_guard inflated repeat_tokens={rec['repeat_tokens']}"


def test_postcompact_restore_never_credits_base64_in_checkpoint() -> None:
    """postcompact_restore.compact_restore_text must not credit stripped base64 as saved tokens."""
    png_b64 = _make_fake_png_b64(800, 600, 120_000)
    body = (
        "## Active Task\n- Keep implementing feature X\n\n"
        f"## Checks Run\n- visual_check (data:image/png;base64,{png_b64}): passed\n"
    )
    res = pcr.compact_restore_text(body)
    assert res["tokens_saved"] < 3_000, f"postcompact_restore inflated tokens_saved={res['tokens_saved']}"


def test_read_cache_dedupe_never_credits_base64_notebook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """read_cache redundant-read block on a base64-heavy .ipynb must not credit base64 chars as saved tokens."""
    png_b64 = _make_fake_png_b64(800, 600, 120_000)
    nb_file = tmp_path / "plot.ipynb"
    nb_content = json.dumps({"cells": [{"outputs": [{"data": {"image/png": png_b64}}]}]})
    nb_file.write_text(nb_content, encoding="utf-8")
    st = os.stat(nb_file)

    snap = tmp_path / "snap"
    snap.mkdir(parents=True)
    monkeypatch.setattr(rc, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(rc, "TRENDS_DB", snap / "trends.db")
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("TOKEN_OPTIMIZER_READ_CACHE_MODE", "block")

    sid = "22222222-2222-2222-2222-222222222222"
    from session_store import SessionStore
    from delta_diff import content_hash

    nb_resolved = str(nb_file.resolve())
    store = SessionStore(sid, snapshot_dir=snap)
    store.upsert_file_entry(nb_resolved, {
        "mtime_ns": st.st_mtime_ns,
        "size_bytes": st.st_size,
        "ranges_seen": [[0, 0]],
        "content_hash": content_hash(nb_content),
        "tokens_est": 700,
        "read_count": 1,
        "last_access": time.time(),
        "last_tool_use_id": "tu_first",
        "pending_read": "",
    })
    store.close()

    logged: list[tuple[str, int]] = []
    monkeypatch.setattr(rc, "_make_store", lambda _sid: SessionStore(_sid, snapshot_dir=snap))
    monkeypatch.setattr(rc, "_log_savings_event", lambda feat, net, *_a, **_kw: (logged.append((feat, net)) or True))
    monkeypatch.setattr(rc, "_emit_pretool_response", lambda *_a, **_kw: None)
    rc.handle_read({
        "tool_name": "Read",
        "tool_use_id": "tu_second",
        "session_id": sid,
        "tool_input": {"file_path": nb_resolved},
    }, mode="block", quiet=True)
    assert logged, "expected redundant_block savings event to fire in block mode"
    _, net_saved = logged[0]
    assert net_saved < 2_000, f"read_cache credited {net_saved} bogus base64 tokens on redundant read"


def test_reread_guide_restore_hints_default_on_and_pretool_steer_default_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Layer 1 restore hints default ON (zero extra turns); Layer 2 PreToolUse steer default OFF (opt-in)."""
    monkeypatch.delenv(prr.ENV_MODE_KEY, raising=False)
    monkeypatch.delenv(getattr(prr, "ENV_STEER_MODE_KEY", "TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER"), raising=False)

    snap = tmp_path / "snap"
    sid = "sess-prr-defaults-1"
    py_file = tmp_path / "engine.py"
    py_file.write_text(
        "\n".join(f"def fn_{i}(x):\n    return x + {i}  # synthetic line padding {i}" for i in range(220)) + "\n",
        encoding="utf-8",
    )
    st = os.stat(py_file)

    class _Store:
        def get_all_file_entries(self):
            return {
                str(py_file): {
                    "mtime_ns": st.st_mtime_ns,
                    "size_bytes": st.st_size,
                    "tokens_est": prr._estimate_tokens_from_bytes(st.st_size),
                    "ranges_seen": [[140, 40]],
                    "last_access": time.time(),
                }
            }

        def get_edited_files(self):
            return [str(py_file)]

    prr.snapshot_from_store(snap, sid, _Store())

    # 1. Layer 1 (restore-time range hints) MUST stay default ON
    assert prr.resolved_mode(snapshot_dir=snap) == "on"
    hints = prr.merge_checkpoint_ranges_and_format_hints(
        snap,
        session_id=sid,
        checkpoint_body=f"## Modified Files\n- {py_file} (line 140-179) [edited]\n",
    )
    assert "## Working File Ranges" in hints

    # 2. Layer 2 (PreToolUse steer) MUST be default OFF (no deny / no extra turn)
    assert hasattr(prr, "resolved_steer_mode"), "postcompact_reread.resolved_steer_mode missing"
    assert prr.resolved_steer_mode(snapshot_dir=snap) == "off"
    steered_default = prr.check_pretool_read(
        snap, session_id=sid, file_path=str(py_file), offset=0, limit=0, mode="soft_block", tool_use_id="tu_def_1"
    )
    assert steered_default is None, "PreToolUse steer must be OFF by default"

    # 3. Opt-in via env enables Layer 2 steer
    monkeypatch.setenv(prr.ENV_STEER_MODE_KEY, "on")
    assert prr.resolved_steer_mode(snapshot_dir=snap) == "on"
    steered_optin = prr.check_pretool_read(
        snap, session_id=sid, file_path=str(py_file), offset=0, limit=0, mode="soft_block", tool_use_id="tu_optin_1"
    )
    assert steered_optin is not None
    assert steered_optin["strategy"] == "working_range"

    # 4. Opt-in via config.json also works when env is unset
    monkeypatch.delenv(prr.ENV_STEER_MODE_KEY, raising=False)
    (snap / "config.json").write_text(json.dumps({prr.CONFIG_STEER_MODE_KEY: "on"}), encoding="utf-8")
    assert prr.resolved_steer_mode(snapshot_dir=snap) == "on"
