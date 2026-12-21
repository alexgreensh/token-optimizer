"""State-machine tests for Checkpoint Capture, Restore & Retention (checkpoint)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import measure  # noqa: E402


def test_reachability_all_named_states_and_invariants(tmp_path, monkeypatch):
    """Drive NONE -> SKIPPED_UNSAFE -> PLACEHOLDER -> CAPTURED_RESTORABLE -> RESTORED_INJECTED -> PRUNED."""
    claude_dir = tmp_path / ".claude"
    snap = tmp_path / "snap"
    cp_dir = tmp_path / "checkpoints"
    q_dir = tmp_path / "qcache"
    for d in (claude_dir / "projects" / "proj1", snap, cp_dir, q_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(measure, "CHECKPOINT_DIR", cp_dir)
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", q_dir)

    # 1. SKIPPED_UNSAFE: unconfined transcript path outside CLAUDE_DIR returns None (I-CP3)
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"type":"user","message":{"role":"user","content":"hi"}}\n', encoding="utf-8")
    assert measure._confine_transcript_path(str(outside)) is None
    assert measure.compact_capture(transcript_path=str(outside), session_id="sess_cp_001", trigger="auto") is None

    # 2. PLACEHOLDER: file with no restorable body never passes _checkpoint_has_restorable_body (I-CP1)
    placeholder = cp_dir / "sess_cp_001-20260101-120000-auto.md"
    placeholder.write_text("# Session Checkpoint\nNo transcript data available.\n", encoding="utf-8")
    assert measure._checkpoint_has_restorable_body(placeholder) is False

    # 3. CAPTURED_RESTORABLE: valid confined transcript with secret redaction
    secret = "sk-ant-api03-CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"
    sid = "sess_cp_001"
    tp = claude_dir / "projects" / "proj1" / f"{sid}.jsonl"
    tp.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": f"Fix auth token {secret} in app.py"}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Updated app.py"}]}}) + "\n",
        encoding="utf-8",
    )
    cp_path = measure.compact_capture(transcript_path=str(tp), session_id=sid, trigger="../bad/trigger")
    assert cp_path is not None and Path(cp_path).is_file()
    # Invariant I-CP4: trigger sanitized (no path traversal)
    assert Path(cp_path).parent == cp_dir
    body = Path(cp_path).read_text(encoding="utf-8")
    assert secret not in body
    assert measure._checkpoint_has_restorable_body(Path(cp_path)) is True

    # 4. Ordering filters placeholders so placeholder NEVER outranks real state (I-CP1)
    now = time.time()
    os.utime(placeholder, (now + 10, now + 10))  # even if placeholder has NEWER mtime
    ordered = measure._order_checkpoints_for_restore([
        {"path": placeholder, "mtime": now + 10, "filename": placeholder.name},
        {"path": Path(cp_path), "mtime": now, "filename": Path(cp_path).name},
    ])
    assert [c["path"] for c in ordered] == [Path(cp_path)]

    # 5. Resumable flag lifecycle: ABSENT -> PRESENT_RELEVANT -> CLEARED
    measure._write_resumable_flag(sid, cp_path, relevant=True)
    flag_path = measure._resumable_flag_path(sid)
    assert flag_path is not None and flag_path.is_file()
    assert json.loads(flag_path.read_text(encoding="utf-8"))["relevant"] is True
    measure._clear_resumable_flag(sid)
    assert not flag_path.exists()

    # 6. PRUNED via _checkpoints_to_prune when exceeding age/count caps
    from datetime import datetime, timedelta
    now_dt = datetime.now()
    old_items = [
        {"path": cp_dir / f"sess_cp_001-2025010{i}-000000.md",
         "created": now_dt - timedelta(days=30),
         "filename": f"sess_cp_001-2025010{i}-000000.md"}
        for i in range(1, 5)
    ]
    to_prune = measure._checkpoints_to_prune(old_items, now=now_dt, days=7, total_max=10, per_session=2)
    assert len(to_prune) == 4


def test_atomic_checkpoint_write_crash_preserves_prior(tmp_path, monkeypatch):
    """Simulated crash at os.replace inside _write_checkpoint_atomic leaves existing checkpoint untouched."""
    monkeypatch.setattr(measure, "CHECKPOINT_DIR", tmp_path)
    cp = tmp_path / "sess-20260101-120000.md"
    cp.write_text("## Existing\nvalid\n", encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    assert measure._write_checkpoint_atomic(cp, "## New\ncontent\n") is False
    assert cp.read_text(encoding="utf-8") == "## Existing\nvalid\n"
    assert list(tmp_path.glob(".checkpoint-*.md")) == []


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D6: _write_resumable_flag writes to a fixed shared p.with_suffix('.json.tmp') path without lock or mkstemp, colliding under concurrent writers",
)
def test_defect_d6_resumable_flag_uses_fixed_shared_temp_file(tmp_path, monkeypatch):
    """Invariant I-CP6: _write_resumable_flag must use a unique per-write temp file (not fixed .json.tmp)."""
    q_dir = tmp_path / "qcache"
    q_dir.mkdir(parents=True)
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", q_dir)

    seen_tmps = []
    real_replace = Path.replace

    def spy_replace(self, target):
        seen_tmps.append(self.name)
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", spy_replace)
    measure._write_resumable_flag("sess_dup_tmp", "/tmp/cp1.md", relevant=True)
    measure._write_resumable_flag("sess_dup_tmp", "/tmp/cp2.md", relevant=True)
    assert len(set(seen_tmps)) == 2
