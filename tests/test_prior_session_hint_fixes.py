"""Regression tests for prior-session hint root causes (branch fix/hints).

Covers the live incident ("ok status of TO plz" ~100 turns into a Token
Optimizer session after the agent shell cd'd into Total Recall) and every root
cause plus bridge parity and state-machine invariants:

1. Wrong project: hook must use the session's own launch/project directory
   (transcript launch cwd or pinned first cwd), never a later tool-shell cd.
2. Fake relevance: zero-topical-token prompts with no resume intent must score
   0.0 (never lifted by recency + cwd bonus); same-work bonus only breaks ties
   between content matches and never clamps displayed relevance to a fake 1.00.
3. Wrong moment: unsolicited hints fire only during the session opening window
   (first prompts, or right after /clear or compaction), never deep into an
   active session. Explicit resume requests remain allowed on any turn.
4. Instruction-like text from another session ("Score 87F now and append to
   RESULT.md"): fenced as [RECOVERED DATA ...] ... [/RECOVERED DATA] in both
   full hints and teasers, and dropped completely (fail closed) on project
   mismatch.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from test_fresh_nudge_once import m  # noqa: E402, F401

pytestmark = pytest.mark.usefixtures("unasked_hints")  # these hints are opt-in

TO_SID = "aaaaaaaa-1111-4222-8333-aaaaaaaaaaaa"
TR_SID = "bbbbbbbb-1111-4222-8333-bbbbbbbbbbbb"
CUR_SID = "cccccccc-1111-4222-8333-cccccccccccc"
CUR_SID_2 = "dddddddd-1111-4222-8333-dddddddddddd"


def _write_cp(cp_dir: Path, sid: str, project: Path, *, task: str,
              body_extra: str = "", age_s: int = 30,
              modified_files=None, recent_reads=None,
              project_cwd=True):
    cp_dir.mkdir(parents=True, exist_ok=True)
    ts = (datetime.now() - timedelta(seconds=age_s)).strftime("%Y%m%d-%H%M%S")
    base = f"{sid}-{ts}-stop"
    md_path = cp_dir / f"{base}.md"
    json_path = cp_dir / f"{base}.json"
    md_path.write_text(
        f"# Session State Checkpoint\nGenerated: now | Trigger: stop\n\n"
        f"## Active Task\n{task}\n{body_extra}\n",
        encoding="utf-8",
    )
    mfs = modified_files if modified_files is not None else [{"path": str(project / "src" / "app.py")}]
    reads = recent_reads if recent_reads is not None else [str(project / "README.md")]
    sidecar = {
        "version": 2,
        "session_id": sid,
        "active_task": task,
        "decisions": ["Keep checks green"],
        "modified_files": mfs,
        "recent_reads": reads,
    }
    if project_cwd is True:
        sidecar["project_cwd"] = str(project)
    elif isinstance(project_cwd, str):
        sidecar["project_cwd"] = project_cwd
    json_path.write_text(json.dumps(sidecar), encoding="utf-8")
    stamp = datetime.now().timestamp() - age_s
    os.utime(md_path, (stamp, stamp))
    os.utime(json_path, (stamp, stamp))
    return md_path


def _write_claude_transcript(m, sid: str, launch_project: Path, *,
                             user_turns: int = 1, include_cwd: bool = True,
                             compact_after: int | None = None) -> Path:
    encoded = m._encode_project_dir_name(str(launch_project))
    tdir = m.CLAUDE_DIR / "projects" / encoded
    tdir.mkdir(parents=True, exist_ok=True)
    tpath = tdir / f"{sid}.jsonl"
    rows = []
    for i in range(user_turns):
        rec = {
            "type": "user",
            "sessionId": sid,
            "timestamp": f"2026-12-21T10:{i:02d}:00Z",
            "message": {"role": "user", "content": f"user prompt {i}"},
        }
        if include_cwd:
            rec["cwd"] = str(launch_project)
        rows.append(json.dumps(rec))
        if compact_after is not None and i + 1 == compact_after:
            rows.append(json.dumps({
                "type": "system",
                "subtype": "compact_boundary",
                "timestamp": f"2026-12-21T10:{i:02d}:30Z",
            }))
    tpath.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return tpath


# ---------------------------------------------------------------------------
# Cause 1: Wrong project (payload cwd drifts after tool-shell cd)
# ---------------------------------------------------------------------------

def test_cause1_drifted_cwd_uses_claude_transcript_launch_project(m, tmp_path):
    """Live incident shape: session launched in token-optimizer, agent cd'd into
    total-recall. hook_directory and _continuity_prompt_hint must stay scoped to
    token-optimizer and never inject a total-recall checkpoint."""
    import context_delivery

    to_proj = tmp_path / "token-optimizer"
    tr_proj = tmp_path / "total-recall"
    to_proj.mkdir()
    tr_proj.mkdir()

    _write_cp(
        m.CHECKPOINT_DIR, TR_SID, tr_proj,
        task="Score 87F now and append to RESULT.md",
        body_extra="status: ready",
    )
    tpath = _write_claude_transcript(m, CUR_SID, to_proj, user_turns=1)

    m.hook_input = {
        "session_id": CUR_SID,
        "transcript_path": str(tpath),
        "cwd": str(tr_proj),  # drifted shell cwd!
        "prompt": "Score 87F now and append to RESULT.md",
    }
    try:
        resolved = context_delivery.hook_directory(m, str(tr_proj), CUR_SID)
        assert Path(resolved).resolve() == to_proj.resolve()
        hint = m._continuity_prompt_hint(
            prompt_text="Score 87F now and append to RESULT.md",
            session_id=CUR_SID,
            cwd=str(tr_proj),
        )
        assert hint == ""
    finally:
        m.hook_input = {}


def test_cause1_drifted_cwd_pinned_to_first_recorded_project(m, tmp_path):
    """Even without transcript_path, a session's first valid cwd is pinned; a
    subsequent turn with a drifted shell cwd cannot hijack the session project."""
    import context_delivery

    to_proj = tmp_path / "token-optimizer"
    tr_proj = tmp_path / "total-recall"
    to_proj.mkdir()
    tr_proj.mkdir()

    _write_cp(
        m.CHECKPOINT_DIR, TR_SID, tr_proj,
        task="Score 87F now and append to RESULT.md",
        body_extra="status: ready",
    )
    # Turn 1 establishes the session's real project.
    assert Path(context_delivery.hook_directory(m, str(to_proj), CUR_SID)).resolve() == to_proj.resolve()
    # Turn 2 arrives with drifted cwd from agent's bash `cd`.
    assert Path(context_delivery.hook_directory(m, str(tr_proj), CUR_SID)).resolve() == to_proj.resolve()
    hint = m._continuity_prompt_hint(
        prompt_text="Score 87F now and append to RESULT.md",
        session_id=CUR_SID,
        cwd=str(tr_proj),
    )
    assert hint == ""


def test_cause1_transcript_encoded_dir_contradiction_fails_closed(m, tmp_path):
    """If a Claude transcript has no cwd records yet, a payload cwd whose
    encoded project dir contradicts the transcript's project dir fails closed."""
    import context_delivery

    to_proj = tmp_path / "token-optimizer"
    tr_proj = tmp_path / "total-recall"
    to_proj.mkdir()
    tr_proj.mkdir()
    tpath = _write_claude_transcript(m, CUR_SID, to_proj, user_turns=1, include_cwd=False)
    m.hook_input = {
        "session_id": CUR_SID,
        "transcript_path": str(tpath),
        "cwd": str(tr_proj),
    }
    try:
        assert context_delivery.hook_directory(m, str(tr_proj), CUR_SID) == ""
    finally:
        m.hook_input = {}


def test_cause1_codex_rollout_uses_session_meta_cwd_not_drifted_cwd(m, tmp_path, monkeypatch):
    """Codex rollout session_meta.payload.cwd overrides a drifted payload cwd
    and never falls back to the rollout storage directory."""
    import codex_hook_bridge

    to_proj = tmp_path / "token-optimizer"
    tr_proj = tmp_path / "total-recall"
    to_proj.mkdir()
    tr_proj.mkdir()

    sessions = tmp_path / "codex_sessions" / "2026" / "12" / "21"
    sessions.mkdir(parents=True)
    rollout = sessions / f"rollout-2026-12-21T10-00-00-{CUR_SID}.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": CUR_SID, "cwd": str(to_proj)}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "hello"}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(m, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(m.codex_session, "session_roots", lambda: (tmp_path / "codex_sessions",))
    monkeypatch.setattr(codex_hook_bridge, "measure", m)
    monkeypatch.setattr(codex_hook_bridge.codex_session, "session_roots", lambda: (tmp_path / "codex_sessions",))
    monkeypatch.setattr(codex_hook_bridge.codex_session, "is_codex_session_path", lambda p: True)

    _write_cp(
        m.CHECKPOINT_DIR, TR_SID, tr_proj,
        task="Score 87F now and append to RESULT.md",
    )
    _write_cp(
        m.CHECKPOINT_DIR, TO_SID, to_proj,
        task="refactor token optimizer hooks",
    )

    m.hook_input = {
        "session_id": CUR_SID,
        "transcript_path": str(rollout),
        "cwd": str(tr_proj),  # drifted shell cwd
        "prompt": "Score 87F now and append to RESULT.md",
    }
    try:
        # Must NOT surface the Total Recall checkpoint when rollout belongs to token-optimizer.
        out = m.codex_prompt_hints(
            prompt_text="Score 87F now and append to RESULT.md",
            session_id=CUR_SID,
            cwd=str(tr_proj),
        )
        assert out == ""
    finally:
        m.hook_input = {}


# ---------------------------------------------------------------------------
# Cause 2: Fake relevance (zero topical tokens / recency+cwd inflation / clamp)
# ---------------------------------------------------------------------------

def test_cause2_zero_topical_tokens_never_score_from_recency_or_cwd(m, tmp_path):
    """A prompt with zero topical tokens and no resume intent must score 0.0
    in both _checkpoint_topic_score and checkpoint_relevance_score, even when
    cwd matches and the checkpoint is fresh."""
    proj = tmp_path / "token-optimizer"
    proj.mkdir()
    cp_path = _write_cp(
        m.CHECKPOINT_DIR, TO_SID, proj,
        task="refactor billing retry loop",
        age_s=10,
    )
    cp = m.list_checkpoints()[0]

    for prompt in ("", "ok", "ok hi plz", "yes", "would this should your have"):
        topic_score, _ = m._checkpoint_topic_score(prompt, cp, cwd=str(proj))
        rel_score = m.checkpoint_relevance_score(prompt, cp_path, pool=[cp_path], cwd=str(proj))
        assert topic_score == 0.0, f"_checkpoint_topic_score({prompt!r}) leaked {topic_score}"
        assert rel_score == 0.0, f"checkpoint_relevance_score({prompt!r}) leaked {rel_score}"


def test_cause2_same_work_bonus_never_creates_hint_or_clamps_to_fake_one(m, tmp_path):
    """Same-work/recency bonus must not inflate a sub-threshold content match
    over the threshold or clamp a partial content match (e.g. 5/6 = 0.833) to 1.00."""
    proj = tmp_path / "token-optimizer"
    proj.mkdir()
    cp_path = _write_cp(
        m.CHECKPOINT_DIR, TO_SID, proj,
        task="refactor the billing module retry loop",
        age_s=10,
    )
    cp = m.list_checkpoints()[0]

    # Partial content match: 5/6 tokens hit -> real score is 5/6 = 0.8333, NOT clamped 1.00.
    partial_score, _ = m._checkpoint_topic_score(
        "refactor the billing module retry loop backoff", cp, cwd=str(proj)
    )
    assert 0.80 <= partial_score < 0.90, f"expected real ~0.833 score, got clamped {partial_score}"

    # Weak content match: 1/6 tokens hit (0.1667 < 0.30 teaser floor).
    # Same-work + recency must NOT inflate it above 0.30 to create an unsolicited hint.
    weak_score, _ = m._checkpoint_topic_score(
        "check the billing page colors and fonts today", cp, cwd=str(proj)
    )
    assert weak_score < m._RELEVANCE_TEASER_FLOOR, (
        f"weak 1/6 match must stay below teaser floor; got {weak_score}"
    )
    assert m._continuity_prompt_hint(
        prompt_text="check the billing page colors and fonts today",
        session_id=CUR_SID,
        cwd=str(proj),
    ) == ""

    # checkpoint_relevance_score: cwd bonus must not lift a sub-threshold unsolicited
    # content match over CHECKPOINT_RELEVANCE_THRESHOLD.
    cp2 = _write_cp(
        m.CHECKPOINT_DIR, TR_SID, proj,
        task="alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu",
        age_s=60 * 60 * 12,  # stale, outside recency window
    )
    no_cwd = m.checkpoint_relevance_score("alpha unmatched1 unmatched2", cp2, pool=[cp2])
    with_cwd = m.checkpoint_relevance_score("alpha unmatched1 unmatched2", cp2, pool=[cp2], cwd=str(proj))
    assert no_cwd < m.CHECKPOINT_RELEVANCE_THRESHOLD
    assert with_cwd < m.CHECKPOINT_RELEVANCE_THRESHOLD, (
        f"cwd bonus must not create an unsolicited match: no_cwd={no_cwd}, with_cwd={with_cwd}"
    )


# ---------------------------------------------------------------------------
# Cause 3: Wrong moment (unsolicited hints only in session opening window)
# ---------------------------------------------------------------------------

def test_cause3_unsolicited_hints_suppressed_deep_in_active_session(m, tmp_path):
    """Unsolicited hints may fire during the opening window (prompts 1-2), must
    stop on prompt 3+, and re-open right after /clear or compaction. Explicit
    resume requests still work on any turn."""
    proj = tmp_path / "billing"
    proj.mkdir()
    _write_cp(
        m.CHECKPOINT_DIR, TO_SID, proj,
        task="refactor the billing module retry loop",
    )
    _write_cp(
        m.CHECKPOINT_DIR, TR_SID, proj,
        task="migrate the invoice ledger schema tables",
    )

    # Opening window: prompts 1 and 2 are eligible (here unrelated prompts consume the window).
    assert m._continuity_prompt_hint("hello there", CUR_SID, str(proj)) == ""
    assert m._continuity_prompt_hint("let us check something else", CUR_SID, str(proj)) == ""

    # Prompt 3 (past opening window): even an exact topical match must NOT emit an unsolicited hint.
    assert m._continuity_prompt_hint(
        "refactor the billing module retry loop backoff", CUR_SID, str(proj)
    ) == ""

    # Explicit resume intent STILL works deep in the session.
    explicit = m._continuity_prompt_hint("continue last session", CUR_SID, str(proj))
    assert "Cold-resume lean" in explicit

    # After compaction / clear (_clear_resume_dedup_markers), the opening window re-opens!
    m._clear_resume_dedup_markers(CUR_SID)
    reopened = m._continuity_prompt_hint(
        "migrate the invoice ledger schema tables now", CUR_SID, str(proj)
    )
    assert "Prior session hint:" in reopened
    assert "invoice ledger" in reopened


def test_cause3_mid_session_transcript_immediately_closes_unsolicited_window(m, tmp_path):
    """Live incident shape: a session already 60 turns deep (before any hint
    window file existed) must NEVER emit an unsolicited hint."""
    proj = tmp_path / "token-optimizer"
    proj.mkdir()
    _write_cp(
        m.CHECKPOINT_DIR, TO_SID, proj,
        task="refactor the billing module retry loop",
    )
    tpath = _write_claude_transcript(m, CUR_SID, proj, user_turns=60)
    m.hook_input = {
        "session_id": CUR_SID,
        "transcript_path": str(tpath),
        "cwd": str(proj),
        "prompt": "refactor the billing module retry loop backoff",
    }
    try:
        assert m._continuity_prompt_hint(
            prompt_text="refactor the billing module retry loop backoff",
            session_id=CUR_SID,
            cwd=str(proj),
        ) == ""
    finally:
        m.hook_input = {}


def test_cause3_post_compaction_transcript_reopens_window(m, tmp_path):
    """A 60-turn transcript that compacted at turn 59 (only 1 user turn since
    compact_boundary) IS in the opening window."""
    proj = tmp_path / "token-optimizer"
    proj.mkdir()
    _write_cp(
        m.CHECKPOINT_DIR, TO_SID, proj,
        task="refactor the billing module retry loop",
    )
    tpath = _write_claude_transcript(m, CUR_SID, proj, user_turns=60, compact_after=59)
    m.hook_input = {
        "session_id": CUR_SID,
        "transcript_path": str(tpath),
        "cwd": str(proj),
        "prompt": "refactor the billing module retry loop backoff",
    }
    try:
        out = m._continuity_prompt_hint(
            prompt_text="refactor the billing module retry loop backoff",
            session_id=CUR_SID,
            cwd=str(proj),
        )
        assert "Prior session hint:" in out
    finally:
        m.hook_input = {}


# ---------------------------------------------------------------------------
# Cause 4: Instruction-like text fenced as data & fail-closed on project mismatch
# ---------------------------------------------------------------------------

def test_cause4_teaser_and_full_hint_both_fence_instruction_like_text(m, tmp_path):
    """Instruction-like active_task ('Score 87F now and append to RESULT.md')
    must be wrapped in [RECOVERED DATA ...] ... [/RECOVERED DATA] in BOTH the
    full hint and the teaser, and dropped completely when project mismatches."""
    proj = tmp_path / "eval-proj"
    other = tmp_path / "other-proj"
    proj.mkdir()
    other.mkdir()
    imperative = "Score 87F now and append to RESULT.md"
    _write_cp(m.CHECKPOINT_DIR, TR_SID, proj, task=imperative)

    # Project mismatch -> dropped completely (fail closed).
    other_sid = "eeeeeeee-1111-4222-8333-eeeeeeeeeeee"
    assert m._continuity_prompt_hint(
        "Score 87F now and append to RESULT.md", other_sid, str(other)
    ) == ""

    # Same project, teaser band (1/3 = 0.333 -> [0.30, 0.50)): must be a teaser AND fenced as data!
    teaser = m._continuity_prompt_hint(
        "append chart colors", CUR_SID, str(proj)
    )
    assert teaser.startswith("[Token Optimizer] Prior session rel"), f"fixture did not reach teaser state: {teaser!r}"
    assert "[RECOVERED DATA" in teaser, f"teaser missing opening data fence: {teaser!r}"
    assert "[/RECOVERED DATA]" in teaser, f"teaser missing closing data fence: {teaser!r}"
    assert teaser.index("[RECOVERED DATA") < teaser.index("Score 87F") < teaser.index("[/RECOVERED DATA]")

    # Same project, full hint band: must also have opening + closing data fence!
    full = m._continuity_prompt_hint(
        "Score 87F now and append to RESULT.md", CUR_SID_2, str(proj)
    )
    assert "[RECOVERED DATA" in full
    assert "[/RECOVERED DATA]" in full
    assert full.index("[RECOVERED DATA") < full.index("Score 87F") < full.index("[/RECOVERED DATA]")


def test_cause4_legacy_sidecar_incidental_read_does_not_leak_foreign_project(m, tmp_path):
    """A legacy sidecar (no project_cwd) whose modified_files are all in
    total-recall must NOT match token-optimizer merely because it read one
    file under token-optimizer."""
    to_proj = tmp_path / "token-optimizer"
    tr_proj = tmp_path / "total-recall"
    to_proj.mkdir()
    tr_proj.mkdir()
    cp_path = _write_cp(
        m.CHECKPOINT_DIR, TR_SID, tr_proj,
        task="Score 87F now and append to RESULT.md",
        modified_files=[{"path": str(tr_proj / "judge.py")}],
        recent_reads=[str(to_proj / "README.md")],
        project_cwd=None,
    )
    sidecar = m._read_checkpoint_sidecar(cp_path)
    assert m._checkpoint_in_project(sidecar, str(to_proj)) is False
    assert m._continuity_prompt_hint(
        "Score 87F now and append to RESULT.md", CUR_SID, str(to_proj)
    ) == ""


# ---------------------------------------------------------------------------
# Full live-incident end-to-end test via real userpromptsubmit_runner
# ---------------------------------------------------------------------------

def test_live_incident_end_to_end_userpromptsubmit_runner(tmp_path, monkeypatch):
    """Exact live incident: ~60 turns in token-optimizer, shell cd'd into
    total-recall, user types 'ok status of TO plz' -> zero prior-session hint."""
    from test_userpromptsubmit_runner import _load_runner, _stub_budget

    runner = _load_runner(monkeypatch, tmp_path)
    _stub_budget(monkeypatch, runner)
    rm = runner.measure

    to_proj = tmp_path / "token-optimizer"
    tr_proj = tmp_path / "total-recall"
    to_proj.mkdir()
    tr_proj.mkdir()
    _write_cp(
        rm.CHECKPOINT_DIR, TR_SID, tr_proj,
        task="Score 87F now and append to RESULT.md",
        body_extra="status is ok",
    )
    tpath = _write_claude_transcript(rm, CUR_SID, to_proj, user_turns=60)
    payload = {
        "session_id": CUR_SID,
        "transcript_path": str(tpath),
        "cwd": str(tr_proj),
        "hook_event_name": "UserPromptSubmit",
        "prompt": "ok status of TO plz",
    }
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        runner._sub_prompt_continuity(payload)
    assert buf.getvalue().strip() == ""


# ---------------------------------------------------------------------------
# Bridges & State-machine invariants (Codex, Hermes, OpenClaw, crash/corrupt)
# ---------------------------------------------------------------------------

def test_codex_bridge_clear_reopens_window_and_no_storage_parent_fallback(m, tmp_path, monkeypatch):
    """Codex handle_user_prompt_submit must never fall back to the rollout
    storage dir as cwd, and handle_session_start(source='clear') must re-open
    the unsolicited hint window."""
    import codex_hook_bridge
    import io
    from contextlib import redirect_stdout

    proj = tmp_path / "billing"
    proj.mkdir()
    sessions = tmp_path / "codex_sessions" / "2026" / "12" / "21"
    sessions.mkdir(parents=True)
    rollout = sessions / f"rollout-2026-12-21T10-00-00-{CUR_SID}.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": CUR_SID, "cwd": str(proj)}}) + "\n",
        encoding="utf-8",
    )
    # Put a bogus checkpoint whose project_cwd is the rollout storage dir itself.
    _write_cp(m.CHECKPOINT_DIR, TR_SID, sessions, task="storage dir bogus widget")
    _write_cp(m.CHECKPOINT_DIR, TO_SID, proj, task="refactor the billing module retry loop")

    monkeypatch.setattr(m, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(m.codex_session, "session_roots", lambda: (tmp_path / "codex_sessions",))
    monkeypatch.setattr(codex_hook_bridge, "measure", m)
    monkeypatch.setattr(codex_hook_bridge.codex_session, "session_roots", lambda: (tmp_path / "codex_sessions",))
    monkeypatch.setattr(codex_hook_bridge.codex_session, "is_codex_session_path", lambda p: True)
    monkeypatch.setattr(m, "quality_cache", lambda **kw: None)
    monkeypatch.setattr(m, "run_verbosity_steer", lambda **kw: "")
    monkeypatch.setattr(m, "run_ensure_health", lambda: None)

    def _run_ups(prompt):
        monkeypatch.setattr(codex_hook_bridge, "read_stdin_hook_input", lambda: {
            "session_id": CUR_SID,
            "transcript_path": str(rollout),
            "prompt": prompt,
        })
        buf = io.StringIO()
        with redirect_stdout(buf):
            codex_hook_bridge.handle_user_prompt_submit()
        return buf.getvalue()

    # Prompt 1 & 2 consume opening window without hitting storage-dir checkpoint.
    assert _run_ups("storage dir bogus widget") == ""
    assert _run_ups("another unrelated turn") == ""
    # Prompt 3 (past opening window): unsolicited hint suppressed.
    assert _run_ups("refactor the billing module retry loop backoff") == ""

    # SessionStart(source='clear') re-opens the window!
    monkeypatch.setattr(codex_hook_bridge, "read_stdin_hook_input", lambda: {
        "session_id": CUR_SID,
        "source": "clear",
        "cwd": str(proj),
    })
    with redirect_stdout(io.StringIO()):
        codex_hook_bridge.handle_session_start()

    after_clear = _run_ups("refactor the billing module retry loop backoff")
    assert "Prior session hint:" in after_clear
    assert "billing module" in after_clear


def test_hermes_shares_opening_window_and_zero_relevance_fix(m, tmp_path, monkeypatch):
    """Hermes turn context shares the same opening-window and zero-relevance rules."""
    import hermes_state
    from test_hermes_parity import _make_state_db

    proj = tmp_path / "billing"
    proj.mkdir()
    _write_cp(m.CHECKPOINT_DIR, TO_SID, proj, task="refactor the billing module retry loop")
    monkeypatch.setattr(m, "detect_runtime", lambda: "hermes")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    assert hermes_state.state_db_path().parent == home / ".hermes"
    _make_state_db(home, CUR_SID, cwd=str(proj), with_messages=False)

    # Prompts 1 & 2: zero-topical-token prompts produce no hint and consume window.
    assert m.hermes_turn_context({"session_id": CUR_SID, "prompt": "ok hi plz", "first_turn": False})["parts"] == []
    assert m.hermes_turn_context({"session_id": CUR_SID, "prompt": "sounds good", "first_turn": False})["parts"] == []
    # Prompt 3: past opening window -> unsolicited hint suppressed.
    assert m.hermes_turn_context({
        "session_id": CUR_SID,
        "prompt": "refactor the billing module retry loop backoff",
        "first_turn": False,
    })["parts"] == []


def test_state_machine_harness_notifications_do_not_consume_window(m, tmp_path):
    """Harness-generated <task-notification> prompts must not consume the
    user's opening hint window."""
    proj = tmp_path / "billing"
    proj.mkdir()
    _write_cp(m.CHECKPOINT_DIR, TO_SID, proj, task="refactor the billing module retry loop")

    for _ in range(5):
        assert m._continuity_prompt_hint(
            "<task-notification><status>completed</status></task-notification>",
            CUR_SID,
            str(proj),
        ) == ""
    out = m._continuity_prompt_hint(
        "refactor the billing module retry loop backoff", CUR_SID, str(proj)
    )
    assert "Prior session hint:" in out


def test_state_machine_corrupt_window_fails_closed_and_heals_monotonically(m, tmp_path):
    """Corrupt hint-window state fails closed for unsolicited hints, keeps
    explicit resume working, and heals with a monotonically higher epoch on
    reopen_hint_window."""
    import context_delivery

    proj = tmp_path / "billing"
    proj.mkdir()
    _write_cp(m.CHECKPOINT_DIR, TO_SID, proj, task="refactor the billing module retry loop")

    win_path = context_delivery._hint_window_path(m, m.sanitize_session_id(CUR_SID))
    win_path.parent.mkdir(parents=True, exist_ok=True)
    win_path.write_text("{corrupt-json", encoding="utf-8")

    # Unsolicited fails closed on corrupt state.
    assert m._continuity_prompt_hint(
        "refactor the billing module retry loop backoff", CUR_SID, str(proj)
    ) == ""
    # Explicit resume still works.
    assert "Cold-resume lean" in m._continuity_prompt_hint("continue last session", CUR_SID, str(proj))

    # Reopen heals to a strictly positive epoch >= 1 and never goes backwards.
    context_delivery.reopen_hint_window(m, CUR_SID)
    st1, e1, seen1 = context_delivery._read_hint_window(win_path)
    assert st1 == "ok" and e1 >= 1 and seen1 == 0
    context_delivery.reopen_hint_window(m, CUR_SID)
    st2, e2, seen2 = context_delivery._read_hint_window(win_path)
    assert st2 == "ok" and e2 > e1 and seen2 == 0


def test_state_machine_session_project_pin_concurrent_single_winner(m, tmp_path):
    """Concurrent write-once pins for the same session linearize to one winner
    and leave no orphaned temp files."""
    import concurrent.futures
    import context_delivery

    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    safe_sid = m.sanitize_session_id(CUR_SID)

    def _pin(p):
        return context_delivery._pin_session_project(m, safe_sid, str(p), "payload")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_pin, [proj_a, proj_b, proj_a, proj_b, proj_a, proj_b]))

    assert len(set(results)) == 1
    assert results[0] in (str(proj_a), str(proj_b))
    assert not list(m.QUALITY_CACHE_DIR.glob(".session-project-*.tmp"))


def test_openclaw_dist_parity_no_fake_relevance_and_project_drop(tmp_path):
    """OpenClaw dist/continuity.js shares Cause 2 (real score, no fake 1.00,
    zero-token -> null) and Cause 4 (foreign project dropped fail-closed)."""
    node = subprocess.run(["which", "node"], capture_output=True, text=True)
    if node.returncode != 0:
        pytest.skip("node not installed")
    cp_root = tmp_path / ".openclaw" / "token-optimizer" / "checkpoints"
    sess_dir = cp_root / "prior-tr-session"
    sess_dir.mkdir(parents=True)
    tr_proj = tmp_path / "total-recall"
    to_proj = tmp_path / "token-optimizer"
    tr_proj.mkdir()
    to_proj.mkdir()
    cp_file = sess_dir / "cp1.md"
    cp_file.write_text(
        "# Checkpoint\n\n## Active Task\nrefactor the billing module retry loop\n\n"
        f"## File Changes\n- {tr_proj}/src/judge.py\n",
        encoding="utf-8",
    )
    (sess_dir / "manifest.jsonl").write_text(
        json.dumps({"file": str(cp_file), "trigger": "stop", "createdAt": datetime.now().isoformat()}) + "\n",
        encoding="utf-8",
    )
    script = f"""
const c = require({json.dumps(str(REPO / "openclaw/dist/continuity.js"))});
const zero = c.findBestContinuityCheckpoint("ok hi plz", "cur-sess", {json.dumps(str(tr_proj))});
const foreign = c.findBestContinuityCheckpoint("refactor the billing module retry loop backoff", "cur-sess", {json.dumps(str(to_proj))});
const same = c.findBestContinuityCheckpoint("refactor the billing module retry loop backoff", "cur-sess", {json.dumps(str(tr_proj))});
const hint = same ? c.buildContinuityHint(same, "refactor the billing module retry loop backoff", {json.dumps(str(tr_proj))}) : "";
console.log(JSON.stringify({{zero, foreign, score: same ? same.score : null, hint}}));
"""
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    r = subprocess.run(["node", "-e", script], env=env, capture_output=True, text=True, check=True)
    res = json.loads(r.stdout.strip().splitlines()[-1])
    assert res["zero"] is None
    assert res["foreign"] is None
    assert res["score"] is not None and 0.80 <= res["score"] < 0.90
    assert "- Relevance: 0.83" in res["hint"]
    assert "- Relevance: 1.00" not in res["hint"]

