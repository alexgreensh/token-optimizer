"""Exercise model-visible continuity through the prompt hook in a private home."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

import pytest

from test_fresh_nudge_once import m
from test_prompt_continuity_harness_dedup import MEASURE
from test_prompt_continuity_topic_dedup import (
    CUR_SID, FULL_PROMPT, OTHER_SID, PRIOR_SID, TEASER_PROMPT, TOPIC,
    _checkpoint, _checkpoint_dir, _env, _full, _hook,
)

pytestmark = pytest.mark.usefixtures("unasked_hints")  # these hints are opt-in


def test_continuity_resume_keeps_approved_save(tmp_path):
    env = _env(tmp_path)
    directory = _checkpoint_dir(env)
    billing = tmp_path / "billing"
    garden = tmp_path / "garden"
    billing.mkdir()
    garden.mkdir()
    _checkpoint(directory, PRIOR_SID, billing, age_s=60)
    _checkpoint(directory, PRIOR_SID, garden, task="Botany catalog")
    text = _hook(env, f"continue session {PRIOR_SID}", CUR_SID, billing)
    assert TOPIC in text
    assert "Botany" not in text and str(garden) not in text


def test_continuity_delivers_one_task_and_never_downgrades(tmp_path):
    env = _env(tmp_path)
    directory = _checkpoint_dir(env)
    project = tmp_path / "project"
    project.mkdir()
    _checkpoint(directory, PRIOR_SID, project, age_s=60)
    _checkpoint(directory, OTHER_SID, project, task=TOPIC + " scheduler")
    text = _hook(env, FULL_PROMPT, CUR_SID, project)
    assert _full(text)
    assert text.count(TOPIC) == 1
    assert _hook(env, TEASER_PROMPT, CUR_SID, project) == ""


def test_continuity_does_not_substitute_a_local_task_for_a_named_foreign_session(m, tmp_path):
    project = tmp_path / "billing"
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, tmp_path / "garden")
    _checkpoint(m.CHECKPOINT_DIR, OTHER_SID, project)
    prompt = f"continue last session {PRIOR_SID}"
    assert m._resume_intent(prompt) and m._extract_session_id_from_prompt(prompt) == PRIOR_SID
    assert m._continuity_prompt_hint(prompt, CUR_SID, str(project)) == ""


def test_continuity_filters_structured_read_paths(m):
    # Keep both names within the per-path display cap on long macOS test roots.
    project = "/work/billing"
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, project)
    path = m.list_checkpoints()[0]["path"].with_suffix(".json")
    side = json.loads(path.read_text())
    side["recent_reads"] = [{"path": "/work/garden/roses.py"}]
    path.write_text(json.dumps(side))
    text = m._continuity_prompt_hint("continue last session", CUR_SID, str(project))
    assert "billing.py" in text and "roses.py" not in text


def test_resume_keeps_prose_and_accounting_in_project(m, tmp_path, monkeypatch):
    a, b = tmp_path / "client-a", tmp_path / "client-b"
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, a, age_s=60)
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, b, task="Unrelated project")
    newest, older = sorted(m.list_checkpoints(), key=lambda cp: cp["filename"], reverse=True)
    for cp, value in ((newest, "foreign"), (older, "local")):
        path = cp["path"].with_suffix(".json")
        side = json.loads(path.read_text())
        side.update(continuation=value, decisions=[value], open_questions=[value],
                    quality={"grade": "F", "score": 13})
        path.write_text(json.dumps(side))
    monkeypatch.setattr(m, "_session_log_row", lambda sid: {"topic": "foreign"})
    logged = []
    monkeypatch.setattr(m, "_log_resume_lean_savings", lambda *args, **kw: logged.append((args, kw)))
    text = m._continuity_prompt_hint("continue last session", CUR_SID, str(a))
    assert TOPIC in text and "local" in text and "foreign" not in text
    assert "Unrelated" not in text and str(b) not in text and "13/100" not in text
    assert m._continuity_prompt_hint("continue last session", CUR_SID, str(a)) == ""
    assert m._continuity_prompt_hint(FULL_PROMPT, CUR_SID, str(a)) == ""
    assert len(logged) == 1
    args, kwargs = logged[0]
    assert args == (PRIOR_SID, text)
    assert kwargs["cwd"] == str(a) and kwargs["checkpoint"]["path"] == older["path"]


def test_resume_prices_only_the_selected_project_and_turn(m, tmp_path, monkeypatch):
    project = tmp_path / "billing"
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, project)
    checkpoint = m.list_checkpoints()[0]
    directory = m.CLAUDE_DIR / "projects" / m._encode_project_dir_name(project)
    directory.mkdir(parents=True)
    path = directory / f"{PRIOR_SID}.jsonl"
    events = []
    monkeypatch.setattr(m, "_log_savings_event", lambda *a, **kw: events.append((a, kw)))
    monkeypatch.setattr(m, "_counted_exact_card", lambda model, *a: (
        {"cache_read": 0.30} if model == "claude-sonnet-4-5" else None))
    block = "Continue the retry loop"
    cutoff = checkpoint["created"].timestamp()
    for cwd, offset, turn_offset in ((tmp_path / "garden", -60, -60), (project, 60, -60),
                                     (project, -60, 60), (project, -60, -60)):
        path.write_text(json.dumps({
            "type": "assistant", "cwd": str(cwd),
            "timestamp": datetime.fromtimestamp(cutoff + turn_offset, timezone.utc).isoformat(),
            "message": {"model": "claude-sonnet-4-5", "usage": {"input_tokens": 100000}},
        }))
        stamp = cutoff + offset
        os.utime(path, (stamp, stamp))
        m._log_resume_lean_savings(PRIOR_SID, block, CUR_SID, checkpoint=checkpoint, cwd=str(project))
        if cwd != project or offset > 0 or turn_offset > 0:
            assert not events
    assert len(events) == 1
    args, kwargs = events[0]
    assert args == ("resume_lean", 100000 - m._RESUME_LEAN_SHARED_PREFIX_TOKENS - m._estimate_tokens(block))
    assert kwargs["cost_per_mtok"] == 0.30 and kwargs["session_id"] == PRIOR_SID


def test_continuity_startup_only_notifies_user(tmp_path):
    env = _env(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    _checkpoint(_checkpoint_dir(env), PRIOR_SID, project)
    result = subprocess.run(
        [sys.executable, str(MEASURE), "compact-restore", "--new-session-only"],
        input=json.dumps({"cwd": str(project), "session_id": CUR_SID}),
        env=env, capture_output=True, text=True, timeout=60, check=True)
    payload = json.loads(result.stdout)
    assert "Cross-session checkpoint" in payload["systemMessage"]
    assert "hookSpecificOutput" not in payload
    assert _full(_hook(env, FULL_PROMPT, CUR_SID, project))


def test_continuity_rejects_storage_parent_as_project(tmp_path):
    env = _env(tmp_path)
    storage = tmp_path / "transcripts"
    _checkpoint(_checkpoint_dir(env), PRIOR_SID, storage)
    result = subprocess.run(
        [sys.executable, str(MEASURE), "prompt-continuity"],
        input=json.dumps({"session_id": CUR_SID, "prompt": FULL_PROMPT,
                          "transcript_path": str(storage / "session.jsonl")}),
        env=env, capture_output=True, text=True, timeout=60, check=True)
    assert result.stdout.strip() == ""


def test_continuity_hermes_uses_session_directory(m, tmp_path, monkeypatch):
    import hermes_state
    from test_hermes_parity import _make_state_db
    a, b = tmp_path / "billing", tmp_path / "garden"
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, a)
    monkeypatch.setattr(m, "detect_runtime", lambda: "hermes")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    assert hermes_state.state_db_path().parent == home / ".hermes"
    for sid, directory in (("missing", None), ("wrong-project", str(b)), (CUR_SID, str(a))):
        if directory:
            _make_state_db(home, sid, cwd=directory, with_messages=False)
        payload = {"prompt": FULL_PROMPT, "first_turn": True, "session_id": sid}
        parts = m.hermes_turn_context(payload)["parts"]
        if directory == str(a):
            assert len(parts) == 1 and TOPIC in parts[0]
        else:
            assert parts == []


def test_continuity_rejects_ambiguous_and_missing_scope(m, tmp_path, monkeypatch, capsys):
    project = tmp_path / "billing"
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, project)
    cp = m.list_checkpoints()[0]
    path = cp["path"].with_suffix(".json")
    side = json.loads(path.read_text())
    side["project_cwd"] = str(tmp_path / "other")
    path.write_text(json.dumps(side))
    assert not m._continuity_prompt_hint("continue last session", CUR_SID, str(project))
    assert not m._continuity_prompt_hint(FULL_PROMPT, CUR_SID, str(project))
    assert not m._checkpoint_in_project({"recent_reads": [f"{project}/../other/test.py"]}, str(project))
    monkeypatch.setattr(m, "_log_savings_event", lambda *args, **kw: pytest.fail("unscoped credit"))
    m.compact_restore(PRIOR_SID, str(project), is_compact=True)
    m.compact_restore(PRIOR_SID, "", is_compact=True)
    path.write_text("{}")
    m.compact_restore(PRIOR_SID, "", is_compact=True)
    assert capsys.readouterr().out == ""


def test_userprompt_advice_only_reaches_ui(tmp_path, monkeypatch, capsys):
    from test_userpromptsubmit_runner import _install_call_recorder, _load_runner, _stub_budget
    runner = _load_runner(monkeypatch, tmp_path)
    _stub_budget(monkeypatch, runner)
    _install_call_recorder(monkeypatch, runner)
    monkeypatch.setattr(runner, "_read_hook_input", lambda: {"session_id": CUR_SID, "prompt": "x"})
    monkeypatch.setattr(runner, "_harness_only_context", lambda: True)
    monkeypatch.setattr(runner.measure, "_continuity_prompt_hint", lambda **kw: "Prior task")

    def warn(**kwargs):
        if kwargs.get("warn"):
            print(json.dumps({"systemMessage": "Context getting full"}))
            print("[Token Optimizer] Quality 60/100.")

    monkeypatch.setattr(runner.measure, "quality_cache", warn)
    assert runner.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hookSpecificOutput"]["additionalContext"] == "Prior task"
    assert "Quality 60/100" in payload["systemMessage"] and "getting full" in payload["systemMessage"]


def test_userprompt_busy_score_writer_suppresses_opted_in_steer(tmp_path, monkeypatch):
    from test_userpromptsubmit_runner import _install_call_recorder, _load_runner, _stub_budget
    runner = _load_runner(monkeypatch, tmp_path)
    _stub_budget(monkeypatch, runner)
    calls = _install_call_recorder(monkeypatch, runner)
    monkeypatch.setenv("TOKEN_OPTIMIZER_VERBOSITY_STEER", "1")
    transcript = tmp_path / f"{CUR_SID}.jsonl"
    transcript.write_text("{}")
    payload = {"session_id": CUR_SID, "transcript_path": str(transcript)}
    lock = runner.measure._acquire_quality_lock(
        runner.measure._quality_cache_path_for(transcript), acquire_timeout=0)
    assert lock
    try:
        runner._sub_verbosity_steer(payload)
        assert not calls["verbosity_steer"]
    finally:
        runner.measure._release_quality_lock(lock)
    runner._sub_verbosity_steer(payload)
    assert len(calls["verbosity_steer"]) == 1


def test_compact_restore_falls_back_only_in_project(m, tmp_path, capsys, monkeypatch):
    a, b = tmp_path / "billing", tmp_path / "garden"
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, a, age_s=120)
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, b, task="Other project", age_s=60)
    _checkpoint(m.CHECKPOINT_DIR, PRIOR_SID, a)
    empty, other, valid = sorted(m.list_checkpoints(), key=lambda cp: cp["filename"], reverse=True)
    for age, cp in enumerate((empty, other, valid)):
        body = "" if not age else ("Other project" if age == 1 else "Billing fix")
        cp["path"].write_text("# Checkpoint\nGenerated: now\n" +
                              (f"## Task\n{body}\n## Context Quality\nScore: 38/100" if body else ""))
        stamp = time.time() - age * 60
        os.utime(cp["path"], (stamp, stamp))
    events = []
    monkeypatch.setattr(m, "_log_savings_event", lambda *args, **kwargs: events.append(args))
    m.compact_restore(PRIOR_SID, str(a), is_compact=True)
    text = capsys.readouterr().out
    assert "Billing fix" in text and "Other project" not in text and "38/100" not in text
    assert len(events) == 1
    monkeypatch.setattr(m, "list_checkpoints", lambda: [empty, other])
    m.compact_restore(PRIOR_SID, str(a), is_compact=True)
    assert not capsys.readouterr().out and len(events) == 1


def test_score_refresh_preserves_verbosity_cooldown(m, tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_VERBOSITY_STEER", "1")
    transcript = tmp_path / f"{CUR_SID}.jsonl"
    transcript.write_text('{"type":"user"}\n')
    cache = m._quality_cache_path_for(transcript)
    cache.write_text(json.dumps({"score": 65, "fill_pct": 80, "_nudge_count": 2}))
    monkeypatch.setattr(m, "_log_savings_event", lambda *a, **kw: None)
    monkeypatch.setattr(m, "_parse_jsonl_for_quality", lambda path: None)
    assert m.run_verbosity_steer(str(transcript), quiet=True, session_id=CUR_SID)
    before = json.loads(cache.read_text())
    for _ in range(3):
        m.quality_cache(quiet=True, session_jsonl=str(transcript), force=True, session_id=CUR_SID)
        after = json.loads(cache.read_text())
        assert after["_nudge_count"] == 2 and after["nudge_count"] == 1
        assert after["last_nudge_time"] == before["last_nudge_time"]
        after["fill_pct"] = 80
        cache.write_text(json.dumps(after))
        assert not m.run_verbosity_steer(str(transcript), quiet=True, session_id=CUR_SID)


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_routing_policy_is_small_stable_and_complete(m, monkeypatch, runtime, tmp_path):
    import injection
    import routing_advisor
    monkeypatch.setattr(m, "detect_runtime", lambda: runtime)
    rendered = m.generate_model_routing_block(trends={"model_mix": {"alpha": 10}})
    assert rendered == m.generate_model_routing_block(trends={"model_mix": {"beta": 99}})
    assert m._estimate_tokens(rendered) <= 70
    for level in ("easy", "standard", "hard"):
        model, effort = routing_advisor.baseline(level, runtime, models=m._resolve_platform_models(runtime))
        assert model in rendered and effort in rendered and level in rendered.lower()
    assert "easy only" in rendered.lower() and "route --task" in rendered
    path = tmp_path / "instructions.md"
    for date in ("2026-11-01T12:00", "2026-11-02T12:00"):
        result = injection.inject_managed_block(path, "MODEL_ROUTING", rendered, timestamp=date)
        assert date not in path.read_text()
    assert result["action"] == "unchanged"
