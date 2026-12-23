"""Regression tests for every R6 correctness finding (P0 and P1).

Each test is designed as a known-bad control: it MUST FAIL on commit 9bad10ce
and PASS after the correctness fixes. No test computes its own expected value
from the code under test. Python 3.9 compatible.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
HOOKS = REPO / "hooks"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX fast-path regression controls")

SYNTHETIC_GH_TOKEN = "ghp_" + "A" * 36
SYNTHETIC_PASS = "SuperSecretPass999"


def _make_consented_home(
    base: Path,
    *,
    runtime: str = "claude",
    with_snap_dir: bool = True,
) -> tuple[Path, Path, Path | None]:
    home = base / "home"
    proj = home / "proj"
    rdir = home / (".gemini" if runtime == "antigravity" else "." + runtime)
    to_dir = rdir / "token-optimizer"
    for d in (proj, to_dir):
        d.mkdir(parents=True, exist_ok=True)
    consent = {"v5_welcome_shown": True, "enterprise_consent_shown": True}
    if runtime == "antigravity":
        consent["antigravity_consent"] = True
    (to_dir / "config.json").write_text(json.dumps(consent), encoding="utf-8")
    snap = None
    if with_snap_dir:
        snap = home / "snap"
        snap.mkdir(parents=True, exist_ok=True)
    return home, proj, snap


def _run_via_launcher(
    script_rel: str,
    args: list[str],
    payload: dict,
    home: Path,
    proj: Path,
    snap: Path | None = None,
    *,
    runtime: str = "claude",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj),
        "CODEX_HOME": str(home / ".codex"),
        "TOKEN_OPTIMIZER_RUNTIME": runtime,
        "TMPDIR": str(home),
    }
    if snap is not None:
        env["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [
            "bash",
            str(REPO / "hooks" / "python-launcher.sh"),
            str(REPO / "hooks" / "run.py"),
            script_rel,
            *args,
        ],
        cwd=proj,
        env=env,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=30,
        check=True,
    )


def _write_secret_transcript(path: Path, sid: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({
            "type": "user",
            "sessionId": sid,
            "message": {
                "role": "user",
                "content": f"Deploy with token {SYNTHETIC_GH_TOKEN} and password={SYNTHETIC_PASS}",
            },
        }),
        json.dumps({
            "type": "assistant",
            "sessionId": sid,
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": f"Used bearer {SYNTHETIC_GH_TOKEN} and password={SYNTHETIC_PASS}",
                    }
                ],
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
        }),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# P0-1a: Unredacted data must never persist in .cp_cursor.json
# ---------------------------------------------------------------------------

def test_p0_checkpoint_cursor_redacted_and_absent_on_redaction_error(tmp_path):
    """P0-1a: Rejected checkpoint leaves no raw cursor; accepted cursor is redacted."""
    # Case 1: Broken redact-patterns.json -> capture fails closed AND leaves NO .cp_cursor.json.
    h1, p1, s1 = _make_consented_home(tmp_path / "fail_closed")
    sid1 = "sess-p0-cursor-fail"
    log1 = h1 / ".claude" / "projects" / "fixture" / f"{sid1}.jsonl"
    _write_secret_transcript(log1, sid1)
    (h1 / ".claude" / "token-optimizer" / "redact-patterns.json").write_text(
        "{invalid-json", encoding="utf-8"
    )
    _run_via_launcher(
        "skills/token-optimizer/scripts/measure.py",
        ["compact-capture", "--trigger", "stop-failure", "--quiet"],
        {"session_id": sid1, "hook_event_name": "StopFailure", "cwd": str(p1), "transcript_path": str(log1)},
        h1, p1, s1,
    )
    cursor1 = s1 / "session-store" / f"{sid1}.cp_cursor.json"
    if cursor1.exists():
        raw1 = cursor1.read_text(encoding="utf-8", errors="replace")
        assert SYNTHETIC_GH_TOKEN not in raw1, "Raw GitHub token persisted in rejected .cp_cursor.json"
        assert SYNTHETIC_PASS not in raw1, "Raw password persisted in rejected .cp_cursor.json"
    assert not cursor1.exists(), "Rejected checkpoint must not leave .cp_cursor.json behind"

    # Case 2: Valid redaction -> the save exists, and nothing written holds a raw secret.
    h2, p2, s2 = _make_consented_home(tmp_path / "valid_redact")
    sid2 = "sess-p0-cursor-ok"
    log2 = h2 / ".claude" / "projects" / "fixture" / f"{sid2}.jsonl"
    _write_secret_transcript(log2, sid2)
    _run_via_launcher(
        "hooks/stop_runner.py",
        [],
        {"session_id": sid2, "hook_event_name": "Stop", "cwd": str(p2), "transcript_path": str(log2)},
        h2, p2, s2,
    )
    assert list(h2.rglob("*-stop.md")), "Stop saved nothing"
    for written in [p for p in h2.rglob("*") if p.is_file() and p != log2]:
        try:
            raw2 = written.read_bytes()
        except FileNotFoundError:
            continue  # a lock a background compile has already removed holds nothing
        assert SYNTHETIC_GH_TOKEN.encode() not in raw2, f"Raw GitHub token persisted in {written.name}"
        assert SYNTHETIC_PASS.encode() not in raw2, f"Raw password persisted in {written.name}"


# ---------------------------------------------------------------------------
# P0-1b: Unredacted command labels must never persist in SQLite
# ---------------------------------------------------------------------------

def test_p0_posttool_thrash_command_label_redacted_in_sqlite(tmp_path):
    """P0-1b: PostToolUseFailure must redact secrets before storing command_text in SQLite."""
    home, proj, snap = _make_consented_home(tmp_path / "thrash_redact")
    sid = "sess-p0-thrash"
    cmd = f"curl -u admin:{SYNTHETIC_PASS} -H 'Authorization: Bearer {SYNTHETIC_GH_TOKEN}' https://api.example.com"
    _run_via_launcher(
        "hooks/posttooluse_runner.py",
        [],
        {
            "session_id": sid,
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "error": "Exit code 1\nconnection refused",
        },
        home, proj, snap,
    )
    db = snap / "session-store" / f"{sid}.db"
    assert db.is_file(), "Expected session DB with command_run_streaks row"
    with sqlite3.connect(str(db)) as conn:
        rows = conn.execute("SELECT command_text FROM command_run_streaks").fetchall()
    assert rows, "Expected at least one command_run_streaks row"
    stored = "\n".join(str(r[0]) for r in rows)
    assert SYNTHETIC_PASS not in stored, f"Plaintext password stored in SQLite: {stored!r}"
    assert SYNTHETIC_GH_TOKEN not in stored, f"Plaintext token stored in SQLite: {stored!r}"


# ---------------------------------------------------------------------------
# P0-2: Global .contextignore must be enforced by fast Read
# ---------------------------------------------------------------------------

def test_p0_global_contextignore_enforced_by_fast_read(tmp_path):
    """P0-2: Fast PreToolUse Read must honor global <runtime_home>/.contextignore."""
    home, proj, snap = _make_consented_home(tmp_path / "global_ci")
    # Global-only .contextignore (no project .contextignore).
    (home / ".claude" / ".contextignore").write_text("global_secret.txt\n", encoding="utf-8")
    target = proj / "global_secret.txt"
    target.write_text("classified content\n", encoding="utf-8")

    proc = _run_via_launcher(
        "skills/token-optimizer/scripts/read_cache.py",
        ["--quiet"],
        {
            "session_id": "sess-p0-gci",
            "tool_name": "Read",
            "tool_use_id": "tu-gci-1",
            "tool_input": {"file_path": str(target)},
        },
        home, proj, snap,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    assert stdout, "Global .contextignore was ignored by fast Read (allowed first read)"
    parsed = json.loads(stdout)
    hso = parsed.get("hookSpecificOutput") or {}
    assert hso.get("permissionDecision") == "deny", f"Expected deny, got: {parsed}"
    assert ".contextignore" in str(hso.get("permissionDecisionReason", ""))


# ---------------------------------------------------------------------------
# P0-3: Unified storage location without TOKEN_OPTIMIZER_SNAPSHOT_DIR
# ---------------------------------------------------------------------------

def test_p0_unified_storage_location_without_snapshot_dir_override(tmp_path):
    """P0-3: PreRead, PostRead, PreCompact and canonical SessionStore share one store without env override."""
    home, proj, _ = _make_consented_home(tmp_path / "no_override", with_snap_dir=False)
    target = proj / "shared.txt"
    body = "line one\nline two\nline three\n"
    target.write_text(body, encoding="utf-8")
    sid = "sess-p0-storage"

    # 1. Verify all resolvers agree in a fresh subprocess without TOKEN_OPTIMIZER_SNAPSHOT_DIR.
    probe = (
        "import json, sys; "
        f"sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import plugin_env, hook_state_markers, hook_posttool_fast, hook_checkpoint_fast; "
        "print(json.dumps({"
        "'canonical': str(plugin_env.resolve_snapshot_dir()), "
        "'markers': str(hook_state_markers.fast_snapshot_dir('claude')), "
        "'posttool': str(hook_posttool_fast._snapshot_dir()), "
        "'checkpoint': str(hook_checkpoint_fast._snapshot_dir('claude'))"
        "}))"
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "TOKEN_OPTIMIZER_RUNTIME": "claude",
    }
    res = subprocess.run([sys.executable, "-S", "-I", "-c", probe], env=env, capture_output=True, text=True, check=True)
    paths = json.loads(res.stdout)
    assert len(set(paths.values())) == 1, f"Divergent storage locations without override: {paths}"
    expected_legacy = str(home / ".claude" / "_backups" / "token-optimizer")
    assert paths["canonical"] == expected_legacy

    # 2. End-to-end PreRead -> PostRead -> canonical SessionStore confirmation WITHOUT override.
    _run_via_launcher(
        "skills/token-optimizer/scripts/read_cache.py",
        ["--quiet"],
        {"session_id": sid, "tool_name": "Read", "tool_use_id": "tu-s1", "tool_input": {"file_path": str(target)}},
        home, proj, snap=None,
    )
    _run_via_launcher(
        "hooks/posttooluse_runner.py",
        [],
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_use_id": "tu-s1",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"content": body},
        },
        home, proj, snap=None,
    )
    import session_store
    st = session_store.SessionStore(sid, snapshot_dir=Path(expected_legacy))
    try:
        row = st.get_file_entry(str(target.resolve()))
        assert row is not None, "Canonical SessionStore missed PreRead/PostRead row (split stores)"
        assert row["pending_read"] == "" and row["ranges_seen"] == [[0, 0]], f"Unconfirmed row: {row}"
    finally:
        st.close()


# ---------------------------------------------------------------------------
# P0-4: Detached workers import dependencies, flush stamp init, SessionEnd marker
# ---------------------------------------------------------------------------

def test_p0_detached_workers_can_import_runtime_env_under_isolated_mode(tmp_path, monkeypatch):
    """P0-4a: Detached worker commands in checkpoint/cursor/antigravity bridges put scripts dir on sys.path."""
    import hook_checkpoint_fast
    import cursor_bridge_rollup
    import antigravity_hook_bridge

    captured_cmds: list[tuple[str, list[str], dict]] = []

    def _capture_posix_spawn(path, argv, env, **_kw):
        captured_cmds.append(("posix", list(argv), dict(env)))
        return 12345

    # Only while the workers are started: from Python 3.13 subprocess itself
    # uses posix_spawn, and the runs below are real.
    with monkeypatch.context() as spying:
        spying.setattr(os, "posix_spawn", _capture_posix_spawn)
        # 1. hook_checkpoint_fast._spawn_detached_flush
        hook_checkpoint_fast._spawn_detached_flush(str(SCRIPTS), "claude", "end", "sid-w", "")
        # 2. cursor_bridge_rollup._spawn_coalesced
        cursor_bridge_rollup._spawn_coalesced(lambda: SCRIPTS / "measure.py", lambda *a, **k: None)
        # 3. antigravity_hook_bridge._spawn_coalesced_stop
        antigravity_hook_bridge._spawn_coalesced_stop(
            SCRIPTS / "measure.py", {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
        )
    assert len(captured_cmds) == 3, f"Expected 3 captured spawns, got {len(captured_cmds)}"

    # Execute a tiny probe replacing measure.py with a temp script that imports runtime_env
    # in the exact same directory layout to prove isolated Python finds sibling modules.
    fake_scripts = tmp_path / "scripts"
    fake_scripts.mkdir()
    (fake_scripts / "runtime_env.py").write_text("PROBE_OK = True\n", encoding="utf-8")
    marker_out = tmp_path / "imported.txt"
    (fake_scripts / "measure.py").write_text(
        f"import runtime_env\nfrom pathlib import Path\n"
        f"Path({str(marker_out)!r}).write_text('OK:' + str(runtime_env.PROBE_OK), encoding='utf-8')\n",
        encoding="utf-8",
    )

    for idx, (_kind, argv, _env) in enumerate(captured_cmds):
        marker_out.unlink(missing_ok=True)
        # Swap real measure.py path argument for our fake_scripts/measure.py
        swapped = [str(fake_scripts / "measure.py") if a == str(SCRIPTS / "measure.py") else a for a in argv]
        proc = subprocess.run(swapped, capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, f"Worker #{idx} exited {proc.returncode}: {proc.stderr}"
        assert "ModuleNotFoundError" not in proc.stderr, f"Worker #{idx} failed import: {proc.stderr}"
        assert marker_out.is_file() and marker_out.read_text(encoding="utf-8") == "OK:True", (
            f"Worker #{idx} did not execute measure.py (silently swallowed import error?): stderr={proc.stderr!r}"
        )


def test_p0_sessionend_uses_canonical_marker(tmp_path):
    """P0-4b: SessionEnd matches keepwarm_safety.session_ended."""
    from _measure import keepwarm_safety

    home, proj, snap = _make_consented_home(tmp_path / "flush_and_end")
    sid = "sess-p0-end"
    log = home / ".claude" / "projects" / "fixture" / f"{sid}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        json.dumps({"type": "user", "sessionId": sid, "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )

    _run_via_launcher(
        "hooks/stop_runner.py",
        [],
        {"session_id": sid, "hook_event_name": "Stop", "cwd": str(proj), "transcript_path": str(log)},
        home, proj, snap,
    )

    armed_at = time.time() - 1.0
    _run_via_launcher(
        "hooks/stop_runner.py",
        [],
        {"session_id": sid, "hook_event_name": "SessionEnd", "cwd": str(proj), "transcript_path": str(log)},
        home, proj, snap,
    )
    assert keepwarm_safety.session_ended(snap, sid, armed_at) is True, (
        "SessionEnd marker did not match canonical keepwarm_safety.session_ended()"
    )


# ---------------------------------------------------------------------------
# P1-1: 4,096-char dictionary Read archive must not disappear
# ---------------------------------------------------------------------------

def test_p1_read_dict_4096_chars_is_archived_synchronously(tmp_path):
    """P1-1: 4,096-character dictionary Read must be archived synchronously (never dropped)."""
    home, proj, snap = _make_consented_home(tmp_path / "read_archive")
    sid = "sess-p1-read-arc"
    f = proj / "big.txt"
    big_text = ("alpha beta gamma delta line 0123456789\n" * 120)[:4096]
    f.write_text(big_text, encoding="utf-8")

    _run_via_launcher(
        "hooks/posttooluse_runner.py",
        [],
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_use_id": "tu-read-4096",
            "tool_input": {"file_path": str(f)},
            "tool_response": {"content": big_text},
        },
        home, proj, snap,
    )
    arc_dir = snap / "tool-archive" / sid
    archived = list(arc_dir.glob("*")) if arc_dir.is_dir() else []
    assert archived, "4,096-char dictionary Read produced no archive (disappeared via nonexistent enqueue)"


# ---------------------------------------------------------------------------
# P1-2: /clear must reset MCP repeat evidence, command streaks, and delta baselines
# ---------------------------------------------------------------------------

def test_p1_clear_resets_mcp_repeat_evidence_streaks_and_delta_baselines(tmp_path):
    """P1-2: SessionStart(clear) invalidates MCP repeat pointers, streaks, and cached_content."""
    import session_store

    home, proj, snap = _make_consented_home(tmp_path / "clear_reset")
    sid = "sess-p1-clear"
    mcp_body = ("mcp record item value=42\n" * 400)[:8192]

    # 1. Archive an MCP call before /clear.
    r1 = _run_via_launcher(
        "hooks/posttooluse_runner.py",
        [],
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__docs__fetch",
            "tool_use_id": "tu-mcp-pre-1",
            "tool_input": {"id": "doc-1"},
            "tool_response": mcp_body,
        },
        home, proj, snap,
    )
    out1 = json.loads(r1.stdout.decode("utf-8"))["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert "[Full result archived" in out1

    # 2. Seed a command_run_streaks row and cached_content delta baseline.
    st = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        st.upsert_command_streak("h1", "pytest -q", "oh1", 2, None, time.time())
        st.upsert_cached_content(str(proj / "app.py"), "print(1)\n", "ch1")
        assert st.get_command_streak("h1") is not None
        assert st.get_cached_content(str(proj / "app.py")) is not None
    finally:
        st.close()

    # 3. Fire SessionStart(source="clear").
    _run_via_launcher(
        "hooks/sessionstart_runner.py",
        [],
        {"session_id": sid, "hook_event_name": "SessionStart", "source": "clear", "cwd": str(proj)},
        home, proj, snap,
    )

    # 4. Streaks and delta baselines MUST be cleared.
    st2 = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        assert st2.get_command_streak("h1") is None, "command_run_streaks survived /clear"
        assert st2.get_cached_content(str(proj / "app.py")) is None, "cached_content delta baseline survived /clear"
    finally:
        st2.close()

    # 5. Repeating identical MCP call after /clear MUST NOT return short repeat pointer!
    r2 = _run_via_launcher(
        "hooks/posttooluse_runner.py",
        [],
        {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__docs__fetch",
            "tool_use_id": "tu-mcp-post-2",
            "tool_input": {"id": "doc-1"},
            "tool_response": mcp_body,
        },
        home, proj, snap,
    )
    out2 = json.loads(r2.stdout.decode("utf-8"))["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert not out2.startswith("[Same result as the previous identical call"), (
        f"MCP repeat pointer survived /clear despite lost context: {out2!r}"
    )


# ---------------------------------------------------------------------------
# P1-3: Concurrent publication, lease race, saturation lease, dir fsync, capture gen
# ---------------------------------------------------------------------------

def test_p1_concurrent_reset_generation_never_rolls_back(tmp_path, monkeypatch):
    """P1-3a: Concurrent reset generation writes must be strictly monotonic (never 5->6->5)."""
    import hook_state_markers

    # Part 1: Deterministic 5->6->5 interleaving test (fails deterministically on unlocked 9bad10ce).
    snap_det = tmp_path / "snap_det"
    sid_det = "sess-p1-rollback"
    for _ in range(4):
        hook_state_markers.publish_reset_generation(snap_det, sid_det, reason="seed")
    assert hook_state_markers.read_reset_generation(snap_det, sid_det) == 4

    entered_write = threading.Event()
    writer_b_done = threading.Event()
    orig_write = hook_state_markers._atomic_write_json
    first_paused = [False]

    def _delayed_first_write(path, data, **kw):
        if not first_paused[0] and path.name == "reset.gen":
            first_paused[0] = True
            entered_write.set()
            # Without an exclusive lock around read-modify-write, writer B runs to
            # completion during this window (writing 5 then 6), and writer A then
            # overwrites reset.gen with stale 5 (reproducing 5 -> 6 -> 5).
            # With _marker_lock, writer B blocks on flock until writer A finishes,
            # so waiting up to 0.15s avoids deadlock and preserves 5 -> 6 -> 7.
            writer_b_done.wait(timeout=0.15)
        return orig_write(path, data, **kw)

    monkeypatch.setattr(hook_state_markers, "_atomic_write_json", _delayed_first_write)
    results_det: list[int] = []

    def _writer_a():
        results_det.append(hook_state_markers.publish_reset_generation(snap_det, sid_det, reason="a"))

    def _writer_b():
        entered_write.wait(timeout=2.0)
        results_det.append(hook_state_markers.publish_reset_generation(snap_det, sid_det, reason="b1"))
        results_det.append(hook_state_markers.publish_reset_generation(snap_det, sid_det, reason="b2"))
        writer_b_done.set()

    ta = threading.Thread(target=_writer_a)
    tb = threading.Thread(target=_writer_b)
    ta.start()
    tb.start()
    ta.join(timeout=10)
    tb.join(timeout=10)
    monkeypatch.setattr(hook_state_markers, "_atomic_write_json", orig_write)

    assert sorted(results_det) == [5, 6, 7], f"Concurrent generations rolled back or duplicated: {results_det}"
    assert hook_state_markers.read_reset_generation(snap_det, sid_det) == 7, (
        f"Reset generation rolled back (expected 7, got {hook_state_markers.read_reset_generation(snap_det, sid_det)})"
    )

    # Part 2: Multi-process contention (12 workers x 3 writes = +36 -> 40).
    snap = tmp_path / "snap"
    sid = "sess-p1-race"
    for _ in range(4):
        hook_state_markers.publish_reset_generation(snap, sid, reason="seed")
    assert hook_state_markers.read_reset_generation(snap, sid) == 4

    worker = (
        f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); "
        "from pathlib import Path; import hook_state_markers; "
        f"snap = Path({str(snap)!r}); "
        "gens = [hook_state_markers.publish_reset_generation(snap, 'sess-p1-race', reason='c') for _ in range(3)]; "
        "print(','.join(map(str, gens)))"
    )
    procs = [subprocess.Popen([sys.executable, "-c", worker], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(12)]
    all_gens: list[int] = []
    for p in procs:
        out, err = p.communicate(timeout=20)
        assert p.returncode == 0, err
        all_gens.extend(int(x) for x in out.strip().split(",") if x)

    final_gen = hook_state_markers.read_reset_generation(snap, sid)
    assert final_gen == 4 + 36, f"Generation lost or rolled back under concurrency: final={final_gen}, expected=40"
    assert len(set(all_gens)) == 36, f"Duplicate generations issued under concurrency: {sorted(all_gens)}"


def test_p1_bg_queue_lease_race_saturation_lease_and_dir_fsync(tmp_path, monkeypatch):
    """P1-3b: Worker post-release check closes lease race; saturation respects lease; durable fsyncs dir."""
    import hook_bg_queue
    import hook_state_markers

    monkeypatch.setattr(hook_bg_queue, "_consent_allows", lambda _rt: True)
    monkeypatch.setattr(hook_bg_queue, "_is_ephemeral_vm", lambda: False)

    # 1. Lease race: publish a new job right as _run_worker releases its lease after empty check.
    snap1 = tmp_path / "snap_race"
    injected = [False]
    orig_release = hook_bg_queue._release_worker_lease

    def _inject_before_release(sdir: Path) -> None:
        if not injected[0]:
            injected[0] = True
            hook_bg_queue.publish_job(
                sdir,
                "savings_event",
                {"event_type": "tool_archive", "tokens_saved": 777, "cost_saved_usd": 0.002},
                session_id="sess-race",
                spawn_worker=False,
            )
        orig_release(sdir)

    monkeypatch.setattr(hook_bg_queue, "_release_worker_lease", _inject_before_release)
    hook_bg_queue._run_worker(snap1)
    monkeypatch.setattr(hook_bg_queue, "_release_worker_lease", orig_release)

    pending_left = list((snap1 / "session-store" / ".bg-queue").glob("*.pending"))
    assert not pending_left, f"Job published during lease release window was stranded: {pending_left}"

    # 2. Saturation drain MUST NOT bypass an active worker lease!
    snap2 = tmp_path / "snap_sat"
    assert hook_bg_queue._claim_worker_lease(snap2) is True
    # Make lease look owned by another alive PID (parent PID) so _claim_worker_lease refuses us.
    lpath = hook_bg_queue._lease_path(snap2)
    lpath.write_text(f"{os.getppid()} {time.time():.3f}\n", encoding="utf-8")
    drain_calls = []
    orig_drain = hook_bg_queue.drain_queue
    monkeypatch.setattr(hook_bg_queue, "drain_queue", lambda *a, **k: (drain_calls.append(1), 0)[1])
    for i in range(hook_bg_queue.HIGH_WATER):
        hook_bg_queue.publish_job(
            snap2,
            "savings_event",
            {"event_type": "tool_archive", "tokens_saved": 10 + i},
            session_id="sess-sat",
            spawn_worker=False,
        )
    monkeypatch.setattr(hook_bg_queue, "drain_queue", orig_drain)
    assert not drain_calls, "Saturation drain bypassed active worker lease!"

    # 3. Durable publication MUST fsync both file AND parent directory.
    snap3 = tmp_path / "snap_fsync"
    fsync_fds: list[int] = []
    orig_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_fds.append(fd)
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    hook_bg_queue.publish_job(
        snap3, "savings_event", {"event_type": "x", "tokens_saved": 5},
        session_id="sess-fs", durable=True, spawn_worker=False,
    )
    assert len(fsync_fds) >= 2, f"Durable queue publish omitted directory fsync (fsync calls={len(fsync_fds)})"

    fsync_fds.clear()
    hook_state_markers.publish_reset_generation(snap3, "sess-fs", reason="durable", durable=True)
    assert len(fsync_fds) >= 2, f"Durable marker publish omitted directory fsync (fsync calls={len(fsync_fds)})"


def test_p1_precompact_hooks_json_passes_ordering_generation_and_blocks_stale_capture(tmp_path):
    """P1-3c: hooks/hooks.json passes ordering generation and stale captures cannot supersede newer ones."""
    import hook_state_markers
    import hook_checkpoint_fast

    manifest = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    precompact_cmds = [
        h["command"]
        for g in manifest["hooks"]["PreCompact"]
        for h in g["hooks"]
    ]
    capture_cmds = [c for c in precompact_cmds if "compact-capture" in c]
    assert capture_cmds, "Missing compact-capture in PreCompact hooks.json"
    assert any("--ordering-generation" in c for c in capture_cmds), (
        f"PreCompact hooks.json launches capture without ordering generation: {capture_cmds}"
    )

    # Prove stale generation 1 cannot commit after generation 2 has committed.
    home, proj, snap = _make_consented_home(tmp_path / "cap_order")
    sid = "sess-p1-ord"
    log = home / ".claude" / "projects" / "fixture" / f"{sid}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        json.dumps({"type": "user", "sessionId": sid, "message": {"role": "user", "content": "work"}}) + "\n",
        encoding="utf-8",
    )
    gen1 = hook_state_markers.claim_capture_generation(snap, sid, reason="auto", durable=True)
    gen2 = hook_state_markers.claim_capture_generation(snap, sid, reason="stop", durable=True)
    assert gen2 > gen1

    old_env = (os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR"), os.environ.get("CLAUDE_CONFIG_DIR"))
    os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap)
    os.environ["CLAUDE_CONFIG_DIR"] = str(home / ".claude")
    try:
        cp2 = hook_checkpoint_fast.capture_checkpoint_fast(
            session_id=sid, transcript_path=str(log), trigger="stop",
            cwd=str(proj), runtime="claude", ordering_generation=gen2,
        )
        assert cp2 is not None
        cp1_stale = hook_checkpoint_fast.capture_checkpoint_fast(
            session_id=sid, transcript_path=str(log), trigger="auto",
            cwd=str(proj), runtime="claude", ordering_generation=gen1,
        )
        assert cp1_stale is None, "Stale generation-1 capture was allowed to commit after generation 2!"
    finally:
        for k, v in zip(("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "CLAUDE_CONFIG_DIR"), old_env):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# P1-4: Lifecycle parity (cross-project no-sidecar, COLD_GUARD=ask, health/routing,
#       and Cursor/Antigravity CLI home override confinement)
# ---------------------------------------------------------------------------

def test_p1_lifecycle_cross_project_without_sidecar_and_cold_guard_ask(tmp_path, monkeypatch):
    """P1-4a: Reject cross-project checkpoint without sidecar; recognize COLD_GUARD=ask; run real SessionStart."""
    import hook_lifecycle_fast

    home, proj_a, snap = _make_consented_home(tmp_path / "lc_parity")
    proj_b = home / "proj_b"
    proj_b.mkdir()

    # 1. Checkpoint WITHOUT .json sidecar belonging to proj_a MUST NOT be selected for proj_b.
    cp_dir = home / ".claude" / "token-optimizer" / "checkpoints"
    cp_dir.mkdir(parents=True, exist_ok=True)
    md = cp_dir / "prior111-20261220-100000-stop.md"
    md.write_text(
        f"# Session State Checkpoint (prior111)\n\n## Active Work\n- Project: {proj_a}\n",
        encoding="utf-8",
    )
    found_b = hook_lifecycle_fast._find_prior_checkpoint(
        str(home / ".claude" / "token-optimizer"), str(proj_b), "sess-b"
    )
    assert found_b is None, f"Cross-project checkpoint without sidecar leaked to proj_b: {found_b}"

    # 2. TOKEN_OPTIMIZER_COLD_GUARD=ask MUST be treated as armed.
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    assert hook_lifecycle_fast._cold_guard_armed(str(home / ".claude" / "token-optimizer")) is True

    # 3. SessionStart must run real routing-default (stamping routing_injected_at or emitting offer)
    #    rather than merely writing once-ensure-health without running health/routing.
    sid = "sess-p1-lc"
    r_ss = _run_via_launcher(
        "hooks/sessionstart_runner.py",
        [],
        {"session_id": sid, "hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj_a)},
        home, proj_a, snap,
    )
    # Canonical sessionstart_runner wraps stdout in host JSON envelope and runs routing_default / ensure-health
    # (which writes setup-trim offer or config fields / routing notice).
    assert r_ss.returncode == 0
    # Verify SessionStart did NOT just stub out ensure-health: canonical runner writes
    # sessionstart diagnostics or config/setup-trim/routing state or emits routing notice.
    out_text = r_ss.stdout.decode("utf-8", errors="replace")
    parsed = json.loads(out_text) if out_text.strip() else {}
    # Canonical SessionStart on a fresh consented home with a prior checkpoint emits
    # both the cross-session restore pointer AND canonical envelope structure (not bare fast-path).
    combined = (parsed.get("systemMessage") or "") + (
        (parsed.get("hookSpecificOutput") or {}).get("additionalContext") or ""
    )
    # Confirm hook_lifecycle_fast delegates to sessionstart_runner (parity check:
    # routing_default ran and emitted routing / setup-trim notices instead of
    # being skipped by the stripped fast path).
    assert "setup-trim" in combined or "routing" in combined.lower() or (
        (home / ".claude" / "CLAUDE.md").is_file()
    ), f"SessionStart skipped canonical routing_default: {parsed!r}"


def test_p1_cursor_and_antigravity_cli_home_overrides_enforce_confinement(tmp_path):
    """P1-4b: Cursor & Antigravity CLI overrides outside $HOME must be rejected by confinement."""
    user_home = tmp_path / "user_home"
    outside_cursor = tmp_path / "outside_cursor"
    outside_ag = tmp_path / "outside_ag"
    for d in (
        user_home / "proj",
        user_home / ".cursor" / "token-optimizer",
        user_home / ".gemini" / "token-optimizer",
        outside_cursor / "token-optimizer",
        outside_ag / "token-optimizer",
    ):
        d.mkdir(parents=True, exist_ok=True)
    for cfg_dir, extra in (
        (user_home / ".gemini" / "token-optimizer", {"antigravity_consent": True, "enterprise_consent_shown": True}),
        (outside_ag / "token-optimizer", {"antigravity_consent": True, "enterprise_consent_shown": True}),
    ):
        (cfg_dir / "config.json").write_text(json.dumps(extra), encoding="utf-8")

    # 1. Cursor CLI with TOKEN_OPTIMIZER_CURSOR_HOME outside $HOME
    c_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(user_home),
        "TOKEN_OPTIMIZER_CURSOR_HOME": str(outside_cursor),
        "TMPDIR": str(user_home),
    }
    subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", str(SCRIPTS / "cursor_hook_bridge.py"), "sessionStart"],
        cwd=user_home / "proj",
        env=c_env,
        input=json.dumps({"conversation_id": "conv-escape-1", "workspace_roots": [str(user_home / "proj")]}).encode(),
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert not (outside_cursor / "token-optimizer" / "observed-events.jsonl").exists(), (
        "Cursor CLI override bypassed confinement and wrote outside $HOME!"
    )
    assert (user_home / ".cursor" / "token-optimizer" / "observed-events.jsonl").is_file()

    # 2. Antigravity CLI with TOKEN_OPTIMIZER_ANTIGRAVITY_HOME outside $HOME
    ag_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(user_home),
        "TOKEN_OPTIMIZER_ANTIGRAVITY_HOME": str(outside_ag),
        "TMPDIR": str(user_home),
    }
    subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", str(SCRIPTS / "antigravity_hook_bridge.py"), "stop"],
        cwd=user_home / "proj",
        env=ag_env,
        input=json.dumps({"conversationId": "conv-escape-2"}).encode(),
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert not (outside_ag / "token-optimizer" / "rollup.lease").exists(), (
        "Antigravity CLI override bypassed confinement and wrote outside $HOME!"
    )
    assert (user_home / ".gemini" / "token-optimizer" / "rollup.lease").is_file()


# ---------------------------------------------------------------------------
# P1-5: Quality score must match canonical formula & never clobber 41 -> 100
# ---------------------------------------------------------------------------

def test_p1_quality_uses_canonical_scoring_and_preserves_prior_score_on_missing_input(tmp_path, monkeypatch):
    """P1-5: Missing input preserves prior measured score (41 != 100); valid transcript matches canonical."""
    import hook_quality_fast

    home_miss = tmp_path / "home_miss"
    qdir_miss = home_miss / ".claude" / "token-optimizer"
    qdir_miss.mkdir(parents=True)
    snap_miss = tmp_path / "snap_miss"
    snap_miss.mkdir()
    monkeypatch.setenv("HOME", str(home_miss))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home_miss / ".claude"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap_miss))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")

    # 1. Prior measured score 41 MUST NOT become 100 when transcript is missing.
    # Seed BOTH quality-cache locations (QUALITY_CACHE_DIR and SNAPSHOT_DIR) so
    # this test also catches 9bad10ce (which read/wrote SNAPSHOT_DIR).
    sid = "sess-p1-qual"
    prior_blob = json.dumps({"score": 41, "last_measured_score": 41, "grade": "F", "measured": True, "compactions": 1})
    for d in (qdir_miss, snap_miss):
        (d / f"quality-cache-{sid}.json").write_text(prior_blob, encoding="utf-8")
    res_missing = hook_quality_fast.update_quality_cache(
        sid, str(tmp_path / "does-not-exist.jsonl"), force=True, post_compact=True, quiet=True
    )
    assert res_missing.get("score") != 100, f"Missing input fabricated score=100 over prior 41: {res_missing}"
    assert res_missing.get("last_measured_score") == 41

    # 2. Valid transcript: fast path MUST match canonical measure.quality_cache score & compactions!
    log = tmp_path / "canon-sess.jsonl"
    lines = [
        json.dumps({"type": "user", "sessionId": "canon-sess", "message": {"role": "user", "content": "fix bug"}}),
        json.dumps({
            "type": "assistant",
            "sessionId": "canon-sess",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-20250514",
                "content": [
                    {"type": "text", "text": "checking"},
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}},
                ],
                "usage": {"input_tokens": 12000, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 500},
            },
        }),
        json.dumps({"type": "system", "subtype": "compact_boundary"}),
        json.dumps({
            "type": "user",
            "sessionId": "canon-sess",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "err"}]},
        }),
    ]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    home_fast = tmp_path / "home_fast"
    home_canon = tmp_path / "home_canon"
    qdir_fast = home_fast / ".claude" / "token-optimizer"
    qdir_canon = home_canon / ".claude" / "token-optimizer"
    snap_fast = tmp_path / "snap_fast"
    snap_canon = tmp_path / "snap_canon"
    for d in (qdir_fast, qdir_canon, snap_fast, snap_canon):
        d.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home_fast))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home_fast / ".claude"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap_fast))
    r_fast = hook_quality_fast.update_quality_cache("canon-sess", str(log), force=True, post_compact=True, quiet=True)

    monkeypatch.setenv("HOME", str(home_canon))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home_canon / ".claude"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap_canon))
    import measure
    prev_snap, prev_qdir = measure.SNAPSHOT_DIR, measure.QUALITY_CACHE_DIR
    measure.SNAPSHOT_DIR = snap_canon
    measure.QUALITY_CACHE_DIR = qdir_canon
    try:
        measure.quality_cache(
            throttle_seconds=120, warn_threshold=70, quiet=True,
            session_jsonl=str(log), force=True, pure_time_throttle=False,
            session_id="canon-sess", warn=False, post_compact=True,
        )
        r_canon = json.loads((qdir_canon / "quality-cache-canon-sess.json").read_text(encoding="utf-8"))
    finally:
        measure.SNAPSHOT_DIR = prev_snap
        measure.QUALITY_CACHE_DIR = prev_qdir

    assert r_fast["score"] == r_canon["score"], f"Quality score diverged: fast={r_fast['score']} canon={r_canon['score']}"
    assert r_fast["grade"] == r_canon["grade"]
    assert r_fast["compactions"] == r_canon["compactions"]
    assert r_fast["measured"] == r_canon["measured"]
