"""Regression tests for project ownership and session selection at delivery."""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from test_fresh_nudge_once import m
from test_hermes_parity import SCRIPTS, _clean_env, _make_state_db, home, plugin
from test_prompt_continuity_topic_dedup import CUR_SID, FULL_PROMPT, PRIOR_SID, TOPIC, _checkpoint

pytestmark = pytest.mark.usefixtures("unasked_hints")  # these hints are opt-in

# Hosts send full paths. "/work/A" has no drive, so it is not one on Windows.
WORK = Path("C:/work" if os.name == "nt" else "/work")


@pytest.mark.parametrize("capture", ["stop", "deferred", "end", "by_id"])
def test_continuity_stop_owns_external_read(m, tmp_path, monkeypatch, capture):
    from test_stop_runner import _load_runner
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "measure", m)
    monkeypatch.setattr(m, "_capture_git_state", lambda cwd: (None, None))
    # Claude Code names this folder after the project: -work-A, on Windows C--work-A.
    path = m.CLAUDE_DIR / "projects" / m._encode_project_dir_name(WORK / "A") / f"{PRIOR_SID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in [
        {"type": "user", "message": {"role": "user", "content": "Private task in A"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": str(WORK / "B" / "manual.md")}},
            {"type": "text", "text": "Private continuation in A"},
        ]}},
    ]))
    payload = {"session_id": PRIOR_SID, "transcript_path": str(path), "cwd": str(WORK / "A")}
    if capture == "by_id":
        runner._sub_compact_capture_stop({"session_id": PRIOR_SID, "cwd": str(WORK / "A")})
    elif capture == "end":
        import session_end
        import spawn_utils
        monkeypatch.setattr(spawn_utils, "spawn_detached",
                            lambda args, **kwargs: m._flush_capture_checkpoint(args[2:]))
        session_end._spawn(dict(payload, hook_event_name="SessionEnd"))
    elif capture == "deferred":
        monkeypatch.setattr(m, "_dispatch_session_end_flush",
                            lambda args, **kwargs: m._flush_capture_checkpoint(args))
        runner._sub_session_end_flush_stop(payload)
    else:
        runner._sub_compact_capture_stop(payload)
    side = m._read_checkpoint_sidecar(m.list_checkpoints()[0]["path"])
    assert side["recent_reads"] == [str(WORK / "B" / "manual.md")]
    assert side["active_task"] == "Private task in A"
    assert not m._continuity_prompt_hint(f"continue session {PRIOR_SID}", CUR_SID, str(WORK / "B"))
    assert side["project_cwd"] == str(WORK / "A")


def test_continuity_stop_does_not_claim_an_unrelated_recent_transcript(m, tmp_path, monkeypatch):
    from test_stop_runner import _load_runner
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "measure", m)
    monkeypatch.setattr(m, "_capture_git_state", lambda cwd: (None, None))
    other = tmp_path / f"{CUR_SID}.jsonl"
    other.write_text(json.dumps({"type": "user", "message": {"content": "Another project"}}))
    monkeypatch.setattr(m, "_find_session_jsonl_by_id", lambda sid: None)
    monkeypatch.setattr(m, "_find_current_session_jsonl", lambda: other)
    runner._sub_compact_capture_stop({"session_id": PRIOR_SID, "cwd": "/work/A"})
    assert not m.list_checkpoints()


def test_id_only_plugin_stop_requires_exact_rollout_and_project(m, tmp_path, monkeypatch):
    import context_delivery
    root = tmp_path / "plugin"
    (root / ".codex-plugin").mkdir(parents=True)
    (root / ".codex-plugin/plugin.json").write_text("{}")
    monkeypatch.setattr(context_delivery, "__file__", str(root / "skills/token-optimizer/scripts/context_delivery.py"))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(m.codex_session, "session_roots", lambda: (sessions,))
    path = sessions / f"rollout-current-{PRIOR_SID}.jsonl"
    cwd = tmp_path / "project"
    cwd.mkdir()

    def resolve(sid, project):
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": str(project)}}))
        return context_delivery.stop_transcript(m, PRIOR_SID, str(cwd))

    assert resolve(PRIOR_SID, cwd) == path.resolve()
    assert resolve(CUR_SID, cwd) is None
    assert resolve(PRIOR_SID, tmp_path / "other") is None
    assert context_delivery.stop_transcript(m, None, str(cwd)) is None


@pytest.mark.parametrize("owner", ["/work/A", "/work/B"])
def test_continuity_reused_id_cannot_import_foreign_direction(m, tmp_path, monkeypatch, owner):
    _save(m, owner, project_cwd=owner,
          task_state={"user_constraints": [{"text": "Prior project rule"}]})
    monkeypatch.setattr(m, "_capture_git_state", lambda cwd: (None, None))
    transcript = tmp_path / "current.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "Current task in B"}}))
    saved = m.compact_capture(session_id=PRIOR_SID, trigger="stop", cwd="/work/B",
                              _trusted_transcript=str(transcript))
    side = m._read_checkpoint_sidecar(saved)
    assert side["active_task"] == "Current task in B"
    if owner == "/work/B":
        assert "Prior project rule" in json.dumps(side)
    else:
        assert "Prior project rule" not in json.dumps(side)


@pytest.mark.parametrize("receiver", ["/work/B", None])
def test_continuity_hermes_rotation_requires_receiver_project(plugin, home, receiver):
    _make_state_db(home, PRIOR_SID, cwd="/proj")
    if receiver:
        _make_state_db(home, CUR_SID, cwd=receiver, with_messages=False)
    subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "--runtime", "hermes",
                    "hermes-checkpoint", "--session", PRIOR_SID, "--trigger", "auto"],
                   env=_clean_env(home), capture_output=True, text=True, timeout=120, check=True)
    plugin.on_post_compaction(session_id=CUR_SID, old_session_id=PRIOR_SID)
    assert plugin._take_pending(CUR_SID) == []


def _save(m, project, task=TOPIC, **fields):
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, project, task=task, kind="auto")
    cp = next(cp for cp in m.list_checkpoints() if cp["trigger"] == "auto")
    path = cp["path"].with_suffix(".json")
    sidecar = json.loads(path.read_text())
    sidecar.update(fields)
    path.write_text(json.dumps(sidecar))
    cp["path"].write_text(f"# Checkpoint\nGenerated: now\n## Task\n{task}\n")
    return cp


@pytest.mark.parametrize("older", [True, False])
def test_continuity_shared_read_keeps_current_compaction(m, capsys, monkeypatch, older):
    project = "/work/B"
    if older:
        _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, project, task="Deploy now", age_s=60)
        old = m.list_checkpoints()[0]["path"]
        old.write_text("# Checkpoint\nGenerated: then\n## Task\nDeploy now\n")
        stamp = old.stat().st_mtime - 60
        os.utime(old, (stamp, stamp))
    cp = _save(m, project, "Cancel deployment per /shared/SKILL.md", project_cwd=project,
               recent_reads=["/shared/SKILL.md"])
    with cp["path"].open("a") as stream:
        stream.write("## Recently Read\n- /shared/SKILL.md\n")
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, project, task="After compact", kind="progressive-20")
    summary = next(save["path"] for save in m.list_checkpoints() if save["trigger"] == "progressive-20")
    stamp = cp["path"].stat().st_mtime + 1
    os.utime(summary, (stamp, stamp))
    monkeypatch.setattr(m, "_log_savings_event", lambda *args, **kwargs: None)
    m.compact_restore(PRIOR_SID, project, is_compact=True)
    text = capsys.readouterr().out
    assert "Cancel deployment" in text
    assert "Deploy now" not in text and "After compact" not in text
    assert "/shared" not in text and "omitted" in text.lower()


@pytest.mark.parametrize("prompt", ["continue last session", FULL_PROMPT])
def test_continuity_mixed_decisions_hide_foreign_paths(m, prompt):
    _save(m, "/work/B", recent_reads=["/work/A/contract"],
          decisions=["Chose /work/A/contract", "Use billing with '/work/A/contract'",
                     r"Chose C:\work\A\contract", "Chose /work/B/contract"])
    text = m._continuity_prompt_hint(prompt, CUR_SID, "/work/B")
    assert "/work/B/contract" in text
    assert "/work/A" not in text and "C:\\work" not in text  # the note names its own file, on C: too
    assert "3 decision(s)" in text


def test_continuity_ambiguous_prefix_never_selects_a_sibling(m):
    project = "/work/B"
    prefix = "019abcd1"
    first = prefix + "-1111-4444-8888-aaaaaaaaaaaa"
    second = prefix + "-1111-4444-8888-bbbbbbbbbbbb"
    _checkpoint(m.CHECKPOINT_DIR, first, project, age_s=60)
    _checkpoint(m.CHECKPOINT_DIR, second, project, task="Different task")
    saves = m.list_checkpoints()
    for ordered in (saves, saves[::-1]):
        assert m._continuity_resume_block(f"continue session {prefix}", ordered, CUR_SID, project) == ""
    assert TOPIC in m._continuity_prompt_hint(f"continue session {first}", CUR_SID, project)


def test_continuity_prefix_accepts_multiple_saves_of_one_session(m):
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, "/work/B", age_s=60)
    old = m.list_checkpoints()[0]["path"]
    stamp = old.stat().st_mtime - 60
    os.utime(old, (stamp, stamp))
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, "/work/B", task="Current work")
    text = m._continuity_prompt_hint(f"continue session {PRIOR_SID[:8]}", CUR_SID, "/work/B")
    assert "Current work" in text


def test_continuity_empty_hint_leaves_full_hint_available(m):
    project = "/work/B"
    cp = _save(m, project, project_cwd=project, modified_files=[], decisions=[],
               recent_reads=["/work/A/contract"])
    assert m._continuity_prompt_hint(FULL_PROMPT, CUR_SID, project) == ""
    path = cp["path"].with_suffix(".json")
    side = json.loads(path.read_text())
    side.update(recent_reads=[project + "/manual.md"])
    path.write_text(json.dumps(side))
    assert TOPIC in m._continuity_prompt_hint(FULL_PROMPT, CUR_SID, project)


def test_continuity_footer_does_not_repeat_resume(m):
    project = "/work/B"
    _save(m, project)
    assert TOPIC in m._continuity_prompt_hint(f"continue session {PRIOR_SID}", CUR_SID, project)
    assert m._continuity_prompt_hint(PRIOR_SID, CUR_SID, project) == ""


@pytest.mark.parametrize("compact", [True, False])
def test_continuity_savings_writer_never_waits(m, monkeypatch, compact):
    m._init_trends_db().close()
    db = m.TRENDS_DB
    project = "/work/B"
    cp = _save(m, project, quality={"model": "claude-sonnet-4-5"})
    monkeypatch.setattr(m, "_transcript_last_turn", lambda *args, **kwargs: (100_000, "claude-sonnet-4-5", 5))
    monkeypatch.setattr(m, "_counted_exact_card", lambda *args: {"cache_read": 0.30})
    monkeypatch.setattr(m, "_checkpoint_restore_recovery_tokens", lambda *args: 1000)
    connect = sqlite3.connect
    timeouts = []
    changes = []

    def observe(*args, **kwargs):
        conn = connect(*args, **kwargs)

        def trace(sql):
            if sql.startswith("INSERT INTO savings_events"):
                timeouts.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            if sql == "COMMIT":
                changes.append(conn.total_changes)

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(sqlite3, "connect", observe)
    if compact:
        m.compact_restore(PRIOR_SID, project, is_compact=True)
    else:
        m._log_resume_lean_savings(PRIOR_SID, "task", CUR_SID, checkpoint=cp, cwd=project)
    conn = connect(db)
    try:
        rows = conn.execute("SELECT event_type, session_id FROM savings_events").fetchall()
        assert rows == [("checkpoint_restore" if compact else "resume_lean", PRIOR_SID)]
    finally:
        conn.close()
    assert timeouts == [0]
    assert changes == [1]


def test_continuity_busy_trends_keeps_recovery_without_phantom_credit(m, monkeypatch, capsys):
    _save(m, "/work/B")
    writer = m._init_trends_db()
    monkeypatch.setattr(m, "_init_trends_db", lambda: pytest.fail("migration on the hook"))
    monkeypatch.setattr(m, "_resolve_session_model", lambda sid: pytest.fail("unscoped model lookup"))
    try:
        writer.execute("BEGIN IMMEDIATE")
        m.compact_restore(PRIOR_SID, "/work/B", is_compact=True)
        assert TOPIC in capsys.readouterr().out
        assert writer.execute("SELECT COUNT(*) FROM savings_events").fetchone() == (0,)
    finally:
        writer.rollback()
        writer.close()
