"""Tests and known-bad controls for Speed Step 6: PreCompact consolidation and constant-time resets."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH = REPO / "scripts"
for _p in (SCRIPTS, BENCH):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hooks_fixtures as bhf  # noqa: E402
import hook_bg_queue  # noqa: E402
import hook_fast_reset  # noqa: E402
import hook_io  # noqa: E402
import hook_state_markers  # noqa: E402
import session_store  # noqa: E402


# Compiling measure.py cold takes 10 to 30 s on Windows. Past its limits a hook answers with
# nothing, and there would be no text to compare.
NO_TIME_LIMITS = {"TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S": "600", "TOKEN_OPTIMIZER_HOOK_BUDGET_MS": "0"}


def _run_hook(script_rel: str, args: list[str], payload: dict, home: Path, proj: Path, snap: Path) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TMPDIR": str(home),
        **NO_TIME_LIMITS,
    }
    return subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", str(REPO / "hooks" / "run.py"), script_rel, *args],
        cwd=proj,
        env=env,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=20,
        check=True,
    )


def _setup_home(tmp_path: Path):
    home = tmp_path / "home"
    proj = home / "project"
    snap = home / "snap"
    for d in (proj, snap, home / ".claude" / "token-optimizer"):
        d.mkdir(parents=True, exist_ok=True)
    (home / ".claude" / "token-optimizer" / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}),
        encoding="utf-8",
    )
    (proj / bhf.FIXTURE_NAME).write_text(bhf.FIXTURE_CODE, encoding="utf-8")
    return home, proj, snap


def test_precompact_consolidated_matches_oracle_bit_for_bit_and_resets(tmp_path):
    home1, proj1, snap1 = _setup_home(tmp_path / "oracle")
    home2, proj2, snap2 = _setup_home(tmp_path / "runner")

    for proj, snap in ((proj1, snap1), (proj2, snap2)):
        bhf.seed_read_cache(proj, snap)
        st = session_store.SessionStore(bhf.SID, snapshot_dir=snap)
        try:
            st.upsert_file_entry(str((proj / bhf.FIXTURE_NAME).resolve()), {
                "mtime_ns": 1700000000000, "size_bytes": len(bhf.FIXTURE_CODE),
                "ranges_seen": [[0, 0]], "content_hash": "abc", "tokens_est": 200, "read_count": 3,
            })
            st.insert_intel_event("Bash", "t1", f"Decision: {bhf.DECISION_TEXT}", len(bhf.DECISION_TEXT))
            st.insert_tool_output(
                tool_use_id="out1", tool_name="Bash", tool_type="bash",
                command_or_path="pytest tests/", output_hash="0123456789abcdef",
                output_chars=4000, output_tokens_est=1000,
                compressed_preview="ok", output_text="ok\n" * 100,
            )
            st.set_meta("session_decisions", json.dumps([bhf.DECISION_TEXT]))
            st.set_meta("current_mode", "debug")
        finally:
            st.close()

    # Oracle: legacy measure.py dynamic-compact-instructions
    env_oracle = {
        "PATH": os.environ["PATH"],
        "HOME": str(home1),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home1 / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj1),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap1),
        "TMPDIR": str(home1),
        "TOKEN_OPTIMIZER_LEGACY_DYNAMIC_COMPACT": "1",
        **NO_TIME_LIMITS,
    }
    oracle = subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", str(REPO / "hooks" / "run.py"),
         "skills/token-optimizer/scripts/measure.py", "dynamic-compact-instructions", "--quiet"],
        cwd=proj1, env=env_oracle,
        input=json.dumps({"session_id": bhf.SID, "hook_event_name": "PreCompact"}).encode("utf-8"),
        capture_output=True, timeout=120, check=True,
    )

    # Candidate: consolidated precompact_runner.py
    cand = _run_hook(
        "hooks/precompact_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "PreCompact"},
        home2, proj2, snap2,
    )

    # Normalize only the tmp_path prefix difference between oracle/ and runner/ homes.
    oracle_text = oracle.stdout.decode("utf-8").replace(str(proj1), "<PROJ>")
    cand_text = cand.stdout.decode("utf-8").replace(str(proj2), "<PROJ>")
    assert cand_text == oracle_text
    assert "COMPACTION GUIDANCE" in cand_text
    assert "CRITICAL DECISIONS" in cand_text

    # Immediately after PreCompact (without running background worker): store appears empty and epoch bumped.
    assert not (snap2 / "read-cache" / f"{bhf.SID}.json").exists()
    st2 = session_store.SessionStore(bhf.SID, snapshot_dir=snap2)
    try:
        assert st2.get_all_file_entries() == {}
        assert st2.get_file_entry(str((proj2 / bhf.FIXTURE_NAME).resolve())) is None
        assert st2.get_reset_epoch() == 1
    finally:
        st2.close()


def _stdin(monkeypatch, data: bytes):
    read, write = os.pipe()
    os.write(write, data)
    os.close(write)
    monkeypatch.setattr(sys, "stdin", os.fdopen(read, encoding="utf-8"))


@pytest.mark.parametrize("sent, got", [
    (b'{"session_id": "s-1"}', {"session_id": "s-1"}), (b"[1]", {}), (b"{", {}), (b"", {}),
    (b'{"a": "' + b"x" * 200 + b'"}', {}),
])
def test_windows_hook_input_is_read_without_select(monkeypatch, sent, got):
    """select() refuses a pipe on Windows. The payload was lost and the guidance stayed general."""
    import select

    def refuses(*_args):
        raise OSError(10038, "not a socket")

    monkeypatch.setattr(hook_io, "_prefetched", None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(select, "select", refuses)
    _stdin(monkeypatch, sent)
    assert hook_state_markers.read_stdin_json(100) == got


def test_hook_input_the_dispatcher_already_read_is_used(monkeypatch):
    monkeypatch.setattr(hook_io, "_prefetched", {"session_id": "s-1"})
    _stdin(monkeypatch, b"")
    assert hook_state_markers.read_stdin_json() == {"session_id": "s-1"}


def test_fast_reset_prevents_stale_revival_and_preserves_nonzero_db_epoch(tmp_path):
    snap = tmp_path / "snap"
    sid = "sess-revival"
    st = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        for _ in range(5):
            st.clear_file_entries()
        assert st.get_reset_epoch() == 5
        st.upsert_file_entry("/proj/a.py", {
            "mtime_ns": 1, "size_bytes": 10, "ranges_seen": [[0, 0]], "tokens_est": 5, "read_count": 2,
        }, expected_reset_epoch=5)
        assert st.get_file_entry("/proj/a.py") is not None
    finally:
        st.close()

    # Fast constant-time reset without opening SQLite.
    assert hook_fast_reset.clear_session_fast(sid, snapshot_dir=snap, reason="cwd_changed") is True

    st2 = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        assert st2.get_reset_epoch() == 6
        assert st2.get_file_entry("/proj/a.py") is None
        assert st2.get_all_file_entries() == {}
        # Stale pre-reset writer (epoch 5) MUST be dropped; cannot revive old cache.
        written = st2.upsert_file_entry("/proj/a.py", {
            "mtime_ns": 1, "size_bytes": 10, "ranges_seen": [[0, 0]], "tokens_est": 5, "read_count": 2,
        }, expected_reset_epoch=5)
        assert written is False
        assert st2.get_file_entry("/proj/a.py") is None
        # Fresh post-reset writer (epoch 6) succeeds.
        written_new = st2.upsert_file_entry("/proj/b.py", {
            "mtime_ns": 2, "size_bytes": 20, "ranges_seen": [[0, 0]], "tokens_est": 10, "read_count": 1,
        }, expected_reset_epoch=6)
        assert written_new is True
        assert st2.get_file_entry("/proj/b.py") is not None
        assert st2.get_file_entry("/proj/a.py") is None
    finally:
        st2.close()

    # Draining the queued clear job must NOT double-bump epoch or erase the post-reset write /proj/b.py.
    hook_bg_queue.drain_queue(snap)
    st3 = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        assert st3.get_reset_epoch() == 6
        assert st3.get_file_entry("/proj/b.py") is not None
    finally:
        st3.close()
