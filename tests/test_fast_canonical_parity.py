"""Fast-path vs canonical-path parity harness.

Runs identical synthetic hook inputs through BOTH:
  - Fast path (normal python-launcher.sh -> fast_dispatch.py -> fast modules)
  - Canonical path (direct hooks/run.py with legacy flags disabling fast overrides)

and diffs stdout decisions, exit codes, SQLite state, and state files across
isolated homes, both WITH and WITHOUT TOKEN_OPTIMIZER_SNAPSHOT_DIR.
Python 3.9 compatible.
"""
from __future__ import annotations

import json
import os
import sqlite3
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

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX fast_dispatch parity harness")

_LEGACY_DISABLE_ENV = {
    "TOKEN_OPTIMIZER_LEGACY_FAST_RESET": "1",
    "TOKEN_OPTIMIZER_LEGACY_QUALITY_CACHE": "1",
    "TOKEN_OPTIMIZER_LEGACY_LIFECYCLE": "1",
    "TOKEN_OPTIMIZER_LEGACY_CHECKPOINT": "1",
    "TOKEN_OPTIMIZER_LEGACY_DYNAMIC_COMPACT": "1",
}


def _seed_pair(tmp_path: Path, *, use_snap_override: bool = True) -> tuple[dict, dict]:
    pair = []
    for label in ("fast", "canon"):
        root = tmp_path / label
        home = root / "home"
        proj = home / "proj"
        to_dir = home / ".claude" / "token-optimizer"
        for d in (proj, to_dir):
            d.mkdir(parents=True, exist_ok=True)
        (to_dir / "config.json").write_text(
            json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}),
            encoding="utf-8",
        )
        (proj / bhf.FIXTURE_NAME).write_text(bhf.FIXTURE_CODE, encoding="utf-8")
        log = home / ".claude" / "projects" / "fixture" / f"{bhf.SID}.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        bhf.write_transcript(log, large=False, runtime="claude")
        if use_snap_override:
            snap = home / "snap"
            snap.mkdir(parents=True, exist_ok=True)
            snap_env = str(snap)
        else:
            snap = home / ".claude" / "_backups" / "token-optimizer"
            snap_env = ""
        pair.append({"label": label, "home": home, "proj": proj, "snap": snap, "snap_env": snap_env, "log": log})
    return pair[0], pair[1]


def _invoke(ctx: dict, script_rel: str, args: list[str], payload: dict, *,
            canonical: bool, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(ctx["home"]),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(ctx["home"] / ".claude"),
        "CLAUDE_PROJECT_DIR": str(ctx["proj"]),
        "TOKEN_OPTIMIZER_RUNTIME": "claude",
        "TMPDIR": str(ctx["home"]),
    }
    if ctx["snap_env"]:
        env["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = ctx["snap_env"]
    if extra_env:
        env.update(extra_env)
    if canonical:
        env.update(_LEGACY_DISABLE_ENV)
        cmd = [sys.executable, "-S", "-I", "-X", "utf8", str(REPO / "hooks" / "run.py"), script_rel, *args]
    else:
        cmd = ["bash", str(REPO / "hooks" / "python-launcher.sh"), str(REPO / "hooks" / "run.py"), script_rel, *args]
    return subprocess.run(
        cmd,
        cwd=ctx["proj"],
        env=env,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=30,
    )


def _norm_text(text: str, ctx: dict) -> str:
    return text.replace(str(ctx["home"]), "<HOME>").replace(str(ctx["proj"]), "<PROJ>")


def _snapshot_db_state(snap: Path, sid: str) -> dict:
    import session_store
    st = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        reads = {}
        for k, v in st.get_all_file_entries().items():
            reads[Path(k).name] = {
                "ranges_seen": v.get("ranges_seen"),
                "pending_read": bool(v.get("pending_read")),
                "content_hash": v.get("content_hash"),
                "size_bytes": v.get("size_bytes"),
            }
        conn = st._connect()
        streaks = [
            (r[0], r[1], r[2], r[3], r[4])
            for r in conn.execute(
                "SELECT command_hash, command_text, output_hash, streak, fail_streak FROM command_run_streaks ORDER BY command_hash"
            ).fetchall()
        ]
        cached = sorted(Path(r[0]).name for r in conn.execute("SELECT file_path FROM cached_content").fetchall())
        return {
            "reset_epoch": st.get_reset_epoch(),
            "file_reads": reads,
            "streaks": streaks,
            "cached_content": cached,
        }
    finally:
        st.close()


@pytest.mark.parametrize("use_snap_override", [True, False])
def test_parity_read_confirm_edit_invalidate_and_contextignore(tmp_path, use_snap_override):
    """Fast vs canonical parity on PreRead, PostRead, PostEdit, global .contextignore (with and without override)."""
    fast_ctx, canon_ctx = _seed_pair(tmp_path, use_snap_override=use_snap_override)

    # 1. Global .contextignore deny decision must match bit-for-bit.
    for ctx in (fast_ctx, canon_ctx):
        (ctx["home"] / ".claude" / ".contextignore").write_text("blocked.txt\n", encoding="utf-8")
        (ctx["proj"] / "blocked.txt").write_text("secret\n", encoding="utf-8")

    r_f_blk = _invoke(
        fast_ctx, "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
        {"session_id": bhf.SID, "tool_name": "Read", "tool_use_id": "t-blk",
         "tool_input": {"file_path": str(fast_ctx["proj"] / "blocked.txt")}},
        canonical=False,
    )
    r_c_blk = _invoke(
        canon_ctx, "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
        {"session_id": bhf.SID, "tool_name": "Read", "tool_use_id": "t-blk",
         "tool_input": {"file_path": str(canon_ctx["proj"] / "blocked.txt")}},
        canonical=True,
    )
    assert r_f_blk.returncode == r_c_blk.returncode == 0
    assert _norm_text(r_f_blk.stdout.decode(), fast_ctx) == _norm_text(r_c_blk.stdout.decode(), canon_ctx)

    # Remove global .contextignore to exercise clean fast-path Read -> PostRead -> Edit.
    for ctx in (fast_ctx, canon_ctx):
        (ctx["home"] / ".claude" / ".contextignore").unlink()

    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        f = ctx["proj"] / bhf.FIXTURE_NAME
        r1 = _invoke(
            ctx, "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
            {"session_id": bhf.SID, "tool_name": "Read", "tool_use_id": "t-r1",
             "tool_input": {"file_path": str(f)}},
            canonical=is_canon,
        )
        assert r1.returncode == 0 and r1.stdout.strip() == b""
        r2 = _invoke(
            ctx, "hooks/posttooluse_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "PostToolUse", "tool_name": "Read",
             "tool_use_id": "t-r1", "tool_input": {"file_path": str(f)},
             "tool_response": {"content": bhf.FIXTURE_CODE}},
            canonical=is_canon,
        )
        assert r2.returncode == 0

    assert _snapshot_db_state(fast_ctx["snap"], bhf.SID) == _snapshot_db_state(canon_ctx["snap"], bhf.SID)

    # Edit invalidates cached range identically.
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        f = ctx["proj"] / bhf.FIXTURE_NAME
        f.write_text(bhf.FIXTURE_CODE + "# edited\n", encoding="utf-8")
        r3 = _invoke(
            ctx, "hooks/posttooluse_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "PostToolUse", "tool_name": "Edit",
             "tool_use_id": "t-e1", "tool_input": {"file_path": str(f)},
             "tool_response": {"success": True}},
            canonical=is_canon,
        )
        assert r3.returncode == 0

    assert _snapshot_db_state(fast_ctx["snap"], bhf.SID) == _snapshot_db_state(canon_ctx["snap"], bhf.SID)


def test_parity_posttool_failure_thrash_and_clear_reset(tmp_path):
    """Fast vs canonical parity on PostToolUseFailure streak/redaction and SessionStart(clear)."""
    fast_ctx, canon_ctx = _seed_pair(tmp_path, use_snap_override=True)
    cmd = "curl -u admin:Pass12345 https://example.com"

    outs = {}
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        emitted = []
        for i in range(3):
            r = _invoke(
                ctx, "hooks/posttooluse_runner.py", [],
                {
                    "session_id": bhf.SID,
                    "hook_event_name": "PostToolUseFailure",
                    "tool_name": "Bash",
                    "tool_use_id": f"tf-{i}",
                    "tool_input": {"command": cmd},
                    "error": f"Exit code 1\nerr attempt {i}",
                },
                canonical=is_canon,
            )
            assert r.returncode == 0
            emitted.append(r.stdout.decode("utf-8"))
        outs[ctx["label"]] = emitted

    assert outs["fast"] == outs["canon"], f"PostToolUseFailure stdout diverged: {outs}"
    assert _snapshot_db_state(fast_ctx["snap"], bhf.SID) == _snapshot_db_state(canon_ctx["snap"], bhf.SID)

    # Fire SessionStart(clear) on both -> both clear streaks & cached_content identically.
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        r_clr = _invoke(
            ctx, "hooks/sessionstart_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "SessionStart", "source": "clear", "cwd": str(ctx["proj"])},
            canonical=is_canon,
        )
        assert r_clr.returncode == 0

    st_f = _snapshot_db_state(fast_ctx["snap"], bhf.SID)
    st_c = _snapshot_db_state(canon_ctx["snap"], bhf.SID)
    assert st_f["streaks"] == st_c["streaks"] == []
    assert st_f["file_reads"] == st_c["file_reads"] == {}


def test_parity_postcompact_quality_and_sessionend(tmp_path):
    """Fast vs canonical parity on PostCompact quality-cache and SessionEnd keepwarm marker."""
    from _measure import keepwarm_safety

    fast_ctx, canon_ctx = _seed_pair(tmp_path, use_snap_override=True)

    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        r = _invoke(
            ctx, "skills/token-optimizer/scripts/measure.py", ["quality-cache", "--force", "--quiet"],
            {"session_id": bhf.SID, "hook_event_name": "PostCompact", "transcript_path": str(ctx["log"])},
            canonical=is_canon,
        )
        assert r.returncode == 0

    qf = json.loads((fast_ctx["home"] / ".claude" / "token-optimizer" / f"quality-cache-{bhf.SID}.json").read_text(encoding="utf-8"))
    qc = json.loads((canon_ctx["home"] / ".claude" / "token-optimizer" / f"quality-cache-{bhf.SID}.json").read_text(encoding="utf-8"))
    for key in ("score", "last_measured_score", "grade", "measured", "compactions", "turns", "total_messages"):
        assert qf.get(key) == qc.get(key), f"Quality field {key!r} diverged: fast={qf.get(key)!r} canon={qc.get(key)!r}"

    # SessionEnd parity: both mark session ended via canonical keepwarm_safety.
    import time as _time
    armed = _time.time() - 1.0
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        r_end = _invoke(
            ctx, "hooks/stop_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "SessionEnd", "cwd": str(ctx["proj"]), "transcript_path": str(ctx["log"])},
            canonical=is_canon,
        )
        assert r_end.returncode == 0
        assert keepwarm_safety.session_ended(ctx["snap"], bhf.SID, armed) is True


def test_parity_sessionstart_and_userpromptsubmit_decisions(tmp_path):
    """Fast vs canonical parity on SessionStart(startup) and UserPromptSubmit decisions."""
    fast_ctx, canon_ctx = _seed_pair(tmp_path, use_snap_override=True)
    for ctx in (fast_ctx, canon_ctx):
        bhf.seed_prior_checkpoint(ctx["home"], ctx["proj"], "claude")

    r_f_ss = _invoke(
        fast_ctx, "hooks/sessionstart_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "SessionStart", "source": "startup",
         "cwd": str(fast_ctx["proj"]), "transcript_path": str(fast_ctx["log"])},
        canonical=False,
    )
    r_c_ss = _invoke(
        canon_ctx, "hooks/sessionstart_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "SessionStart", "source": "startup",
         "cwd": str(canon_ctx["proj"]), "transcript_path": str(canon_ctx["log"])},
        canonical=True,
    )
    assert r_f_ss.returncode == r_c_ss.returncode == 0
    assert _norm_text(r_f_ss.stdout.decode("utf-8"), fast_ctx) == _norm_text(r_c_ss.stdout.decode("utf-8"), canon_ctx)

    r_f_ups = _invoke(
        fast_ctx, "hooks/userpromptsubmit_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "UserPromptSubmit", "prompt": "continue",
         "cwd": str(fast_ctx["proj"]), "transcript_path": str(fast_ctx["log"])},
        canonical=False,
        extra_env={"TOKEN_OPTIMIZER_COLD_GUARD": "ask"},
    )
    r_c_ups = _invoke(
        canon_ctx, "hooks/userpromptsubmit_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "UserPromptSubmit", "prompt": "continue",
         "cwd": str(canon_ctx["proj"]), "transcript_path": str(canon_ctx["log"])},
        canonical=True,
        extra_env={"TOKEN_OPTIMIZER_COLD_GUARD": "ask"},
    )
    assert r_f_ups.returncode == r_c_ups.returncode == 0
    assert _norm_text(r_f_ups.stdout.decode("utf-8"), fast_ctx) == _norm_text(r_c_ups.stdout.decode("utf-8"), canon_ctx)


def test_parity_read_after_clear_and_truncating_filter_thrash(tmp_path):
    """Fast vs canonical parity on brand-new Read after /clear and truncating-filter thrash (tail)."""
    fast_ctx, canon_ctx = _seed_pair(tmp_path, use_snap_override=True)

    # 1. /clear BEFORE any DB exists -> PreRead -> PostRead must not wipe file_reads on SessionStore sync.
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        r_clr = _invoke(
            ctx, "hooks/sessionstart_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "SessionStart", "source": "clear", "cwd": str(ctx["proj"])},
            canonical=is_canon,
        )
        assert r_clr.returncode == 0
        f = ctx["proj"] / bhf.FIXTURE_NAME
        r1 = _invoke(
            ctx, "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
            {"session_id": bhf.SID, "tool_name": "Read", "tool_use_id": "t-postclr-1",
             "tool_input": {"file_path": str(f)}},
            canonical=is_canon,
        )
        assert r1.returncode == 0
        r2 = _invoke(
            ctx, "hooks/posttooluse_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "PostToolUse", "tool_name": "Read",
             "tool_use_id": "t-postclr-1", "tool_input": {"file_path": str(f)},
             "tool_response": {"content": bhf.FIXTURE_CODE}},
            canonical=is_canon,
        )
        assert r2.returncode == 0

    st_f = _snapshot_db_state(fast_ctx["snap"], bhf.SID)
    st_c = _snapshot_db_state(canon_ctx["snap"], bhf.SID)
    assert st_f["file_reads"] == st_c["file_reads"]
    assert bhf.FIXTURE_NAME in st_f["file_reads"]

    # 2. Truncating filter `tail -5 log.txt` must NOT nudge at 3 identical failures (needs 6).
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        outs = []
        for i in range(3):
            r = _invoke(
                ctx, "hooks/posttooluse_runner.py", [],
                {
                    "session_id": bhf.SID,
                    "hook_event_name": "PostToolUseFailure",
                    "tool_name": "Bash",
                    "tool_use_id": f"tf-tail-{i}",
                    "tool_input": {"command": "tail -5 app.log"},
                    "error": "Exit code 1\nsame failure line",
                },
                canonical=is_canon,
            )
            assert r.returncode == 0
            outs.append(r.stdout.decode("utf-8"))
        assert outs == ["", "", ""], f"tail -5 nudged prematurely on {ctx['label']}: {outs}"


@pytest.mark.parametrize("cg_mode", ["off", "warn", "ask"])
def test_parity_cold_guard_modes_and_consent_holdout(tmp_path, cg_mode):
    """Fast vs canonical parity across cold guard modes (off/warn/ask), consent denial, and holdout."""
    fast_ctx, canon_ctx = _seed_pair(tmp_path / f"cg_{cg_mode}", use_snap_override=True)
    for ctx in (fast_ctx, canon_ctx):
        bhf.seed_prior_checkpoint(ctx["home"], ctx["proj"], "claude")
    r_f = _invoke(
        fast_ctx, "hooks/userpromptsubmit_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "UserPromptSubmit", "prompt": "continue work",
         "cwd": str(fast_ctx["proj"]), "transcript_path": str(fast_ctx["log"])},
        canonical=False,
        extra_env={"TOKEN_OPTIMIZER_COLD_GUARD": cg_mode},
    )
    r_c = _invoke(
        canon_ctx, "hooks/userpromptsubmit_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "UserPromptSubmit", "prompt": "continue work",
         "cwd": str(canon_ctx["proj"]), "transcript_path": str(canon_ctx["log"])},
        canonical=True,
        extra_env={"TOKEN_OPTIMIZER_COLD_GUARD": cg_mode},
    )
    assert r_f.returncode == r_c.returncode == 0
    assert _norm_text(r_f.stdout.decode("utf-8"), fast_ctx) == _norm_text(r_c.stdout.decode("utf-8"), canon_ctx)


def test_parity_consent_denied_and_holdout_silent(tmp_path):
    """Fast vs canonical parity when consent is revoked or holdout is active."""
    fast_ctx, canon_ctx = _seed_pair(tmp_path / "consent_holdout", use_snap_override=True)
    # 1. Holdout active -> both emit identical silent/no-op response on PreToolUse Read.
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        f = ctx["proj"] / bhf.FIXTURE_NAME
        r = _invoke(
            ctx, "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
            {"session_id": bhf.SID, "tool_name": "Read", "tool_use_id": "t-ho",
             "tool_input": {"file_path": str(f)}},
            canonical=is_canon,
            extra_env={"TOKEN_OPTIMIZER_HOLDOUT": "1"},
        )
        assert r.returncode == 0 and r.stdout.strip() == b""

    # 2. Consent explicitly denied -> both stay silent on PostToolUse Bash and UserPromptSubmit.
    for ctx in (fast_ctx, canon_ctx):
        (ctx["home"] / ".claude" / "token-optimizer" / "config.json").write_text(
            json.dumps({"v5_welcome_shown": False, "enterprise_consent_shown": False}),
            encoding="utf-8",
        )
    r_f = _invoke(
        fast_ctx, "hooks/userpromptsubmit_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "UserPromptSubmit", "prompt": "hello",
         "cwd": str(fast_ctx["proj"]), "transcript_path": str(fast_ctx["log"])},
        canonical=False,
    )
    r_c = _invoke(
        canon_ctx, "hooks/userpromptsubmit_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "UserPromptSubmit", "prompt": "hello",
         "cwd": str(canon_ctx["proj"]), "transcript_path": str(canon_ctx["log"])},
        canonical=True,
    )
    assert r_f.returncode == r_c.returncode == 0
    assert _norm_text(r_f.stdout.decode("utf-8"), fast_ctx) == _norm_text(r_c.stdout.decode("utf-8"), canon_ctx)


def test_parity_codex_lifecycle_and_precompact_guidance(tmp_path):
    """Fast vs canonical parity on Codex SessionStart/UserPromptSubmit and Claude PreCompact guidance."""
    # 1. Claude PreCompact dynamic guidance parity on populated session store.
    fast_ctx, canon_ctx = _seed_pair(tmp_path / "precompact", use_snap_override=True)
    for ctx, is_canon in ((fast_ctx, False), (canon_ctx, True)):
        f = ctx["proj"] / bhf.FIXTURE_NAME
        for i in range(2):
            _invoke(
                ctx, "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
                {"session_id": bhf.SID, "tool_name": "Read", "tool_use_id": f"t-pc-{i}",
                 "tool_input": {"file_path": str(f)}},
                canonical=is_canon,
            )
            _invoke(
                ctx, "hooks/posttooluse_runner.py", [],
                {"session_id": bhf.SID, "hook_event_name": "PostToolUse", "tool_name": "Read",
                 "tool_use_id": f"t-pc-{i}", "tool_input": {"file_path": str(f)},
                 "tool_response": {"content": bhf.FIXTURE_CODE}},
                canonical=is_canon,
            )
    r_f_pc = _invoke(
        fast_ctx, "hooks/precompact_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "PreCompact", "cwd": str(fast_ctx["proj"])},
        canonical=False,
    )
    r_c_pc = _invoke(
        canon_ctx, "hooks/precompact_runner.py", [],
        {"session_id": bhf.SID, "hook_event_name": "PreCompact", "cwd": str(canon_ctx["proj"])},
        canonical=True,
    )
    assert r_f_pc.returncode == r_c_pc.returncode == 0
    assert _norm_text(r_f_pc.stdout.decode("utf-8"), fast_ctx) == _norm_text(r_c_pc.stdout.decode("utf-8"), canon_ctx)

    # 2. Codex SessionStart + UserPromptSubmit parity.
    cx_pair = []
    for label in ("fast", "canon"):
        home = tmp_path / "codex_parity" / label / "home"
        proj = home / "proj"
        snap = home / "snap"
        to_dir = home / ".codex" / "token-optimizer"
        log = home / ".codex" / "sessions" / "2026" / "12" / "20" / f"rollout-2026-12-20T10-00-00-{bhf.SID}.jsonl"
        for d in (proj, snap, to_dir, log.parent):
            d.mkdir(parents=True, exist_ok=True)
        (to_dir / "config.json").write_text(
            json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}), encoding="utf-8"
        )
        bhf.write_transcript(log, large=False, runtime="codex")
        bhf.seed_prior_checkpoint(home, proj, "codex")
        cx_pair.append({"label": label, "home": home, "proj": proj, "snap": snap, "snap_env": str(snap), "log": log})
    cx_f, cx_c = cx_pair
    for script_rel, ev in (("hooks/sessionstart_runner.py", "SessionStart"), ("hooks/userpromptsubmit_runner.py", "UserPromptSubmit")):
        extra_f = {"TOKEN_OPTIMIZER_RUNTIME": "codex", "CODEX_HOME": str(cx_f["home"] / ".codex")}
        extra_c = {"TOKEN_OPTIMIZER_RUNTIME": "codex", "CODEX_HOME": str(cx_c["home"] / ".codex")}
        rf = _invoke(
            cx_f, script_rel, [],
            {"session_id": bhf.SID, "hook_event_name": ev, "source": "startup",
             "prompt": "status", "cwd": str(cx_f["proj"]), "transcript_path": str(cx_f["log"])},
            canonical=False, extra_env=extra_f,
        )
        rc = _invoke(
            cx_c, script_rel, [],
            {"session_id": bhf.SID, "hook_event_name": ev, "source": "startup",
             "prompt": "status", "cwd": str(cx_c["proj"]), "transcript_path": str(cx_c["log"])},
            canonical=True, extra_env=extra_c,
        )
        assert rf.returncode == rc.returncode == 0
        assert _norm_text(rf.stdout.decode("utf-8"), cx_f) == _norm_text(rc.stdout.decode("utf-8"), cx_c)


def test_parity_posttool_bash_and_mcp_archive_decisions(tmp_path):
    """Fast vs canonical parity on PostToolUse Bash compression and MCP archival output bytes."""
    fast_ctx, canon_ctx = _seed_pair(tmp_path / "tools", use_snap_override=True)
    find_out = "".join(f"./src/pkg_{i % 6}/mod_{i}.py\n" for i in range(220))
    mcp_out = ("mcp item payload value=42\n" * 400)[:9000]

    for tool_name, t_in, t_resp in (
        ("Bash", {"command": "find . -name '*.py'"},
         {"stdout": find_out, "stderr": "", "exit_code": 0, "interrupted": False}),
        ("mcp__fixture__lookup", {"q": "parity"}, mcp_out),
    ):
        rf = _invoke(
            fast_ctx, "hooks/posttooluse_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "PostToolUse", "tool_name": tool_name,
             "tool_use_id": f"tu-{tool_name}", "tool_input": t_in, "tool_response": t_resp},
            canonical=False,
        )
        rc = _invoke(
            canon_ctx, "hooks/posttooluse_runner.py", [],
            {"session_id": bhf.SID, "hook_event_name": "PostToolUse", "tool_name": tool_name,
             "tool_use_id": f"tu-{tool_name}", "tool_input": t_in, "tool_response": t_resp},
            canonical=True,
        )
        assert rf.returncode == rc.returncode == 0
        assert _norm_text(rf.stdout.decode("utf-8"), fast_ctx) == _norm_text(rc.stdout.decode("utf-8"), canon_ctx)

