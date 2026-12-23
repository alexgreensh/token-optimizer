"""Tests for zero-loss post-compaction file re-read guide & savings accounting.

Covers:
  - End-to-end PreCompact -> SessionStart restore range hints -> PreToolUse(Read) steering
  - Quality guarantees: insistent model always gets full file; changed files always pass;
    ranged Reads never blocked; widened reads allowed & earn $0; small files untouched
  - Explicit state machine transitions, monotonic generation, vacuously-true state coverage
  - Crash consistency, fail-closed on corrupt/symlink state, concurrency, idempotency
  - Redaction before disk (zero secret paths, zero file contents persisted)
  - Per-user savings events (estimated tier, dated model cards, net of extra turn)
  - Dashboard rendering via assets/lever_savings.js
"""
from __future__ import annotations

import concurrent.futures
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ASSETS = REPO / "skills" / "token-optimizer" / "assets"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import postcompact_reread as prr  # noqa: E402
import postcompact_reread_savings as prrs  # noqa: E402
import postcompact_restore as pcr  # noqa: E402


def _make_large_py(path: Path, n_lines: int = 420) -> Path:
    lines = []
    for i in range(1, n_lines + 1):
        if i % 35 == 1:
            lines.append(f"def compute_block_{i}(value, factor=2):")
        else:
            lines.append(f"    step_{i} = value * factor + {i}  # deterministic billing calculation line {i}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_large_log(path: Path, n_lines: int = 600) -> Path:
    lines = [f"2026-12-20T10:00:{i%60:02d}Z INFO worker={i%8} status=ok payload=synthetic_record_{i:04d}" for i in range(1, n_lines + 1)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class _FakeStore:
    def __init__(self, entries: dict, edited: set = None):
        self._entries = entries
        self._edited = edited or set()

    def get_all_file_entries(self):
        return dict(self._entries)

    def get_edited_files(self):
        return list(self._edited)


class _FakeFacade:
    PRICING_TIERS = {
        "anthropic": {
            "claude-sonnet-4-6": {
                "input": 3.0,
                "output": 15.0,
                "cache_read": 0.3,
                "cache_write": 3.75,
                "cache_write_1h": 6.0,
            }
        }
    }

    def _load_pricing_tier(self):
        return "anthropic"

    def _counted_exact_card(self, model, tier_data, prompt_tokens=None, as_of=None):
        assert as_of is not None, "must pass explicit dated as_of"
        return tier_data.get(model)

    def _counted_table(self, conn, name):
        return name


def _init_trends_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE savings_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            event_type TEXT NOT NULL,
            tokens_saved INTEGER DEFAULT 0,
            cost_saved_usd REAL DEFAULT 0.0,
            session_id TEXT,
            session_uuid TEXT,
            detail TEXT,
            model TEXT,
            unjoinable INTEGER DEFAULT 0,
            origin TEXT,
            backfill_key TEXT
        )"""
    )
    conn.commit()
    return conn


def test_layer1_restore_emits_working_file_ranges_and_layer2_steers_with_zero_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(prr.ENV_STEER_MODE_KEY, "on")
    snap = tmp_path / "snap"
    sid = "sess-prr-e2e-001"
    py_file = _make_large_py(tmp_path / "billing_engine.py", 420)
    st = os.stat(py_file)

    store = _FakeStore(
        entries={
            str(py_file): {
                "mtime_ns": st.st_mtime_ns,
                "size_bytes": st.st_size,
                "tokens_est": prr._estimate_tokens_from_bytes(st.st_size),
                "ranges_seen": [[140, 40]],
                "last_access": time.time(),
            }
        },
        edited={str(py_file)},
    )
    rec = prr.snapshot_from_store(snap, sid, store)
    assert rec["state"] == prr.SESSION_ACTIVE
    assert rec["generation"] == 1

    # Duplicate empty snapshot (SessionStart --clear-compacted after PreCompact --clear) MUST preserve frozen files!
    rec2 = prr.snapshot_from_store(snap, sid, _FakeStore(entries={}))
    assert rec2["state"] == prr.SESSION_ACTIVE
    assert len(rec2["files"]) == 1

    # Layer 1: compact_restore injects compact Working File Ranges pointing at padded Read(offset, limit)
    hints = prr.merge_checkpoint_ranges_and_format_hints(
        snap,
        session_id=sid,
        checkpoint_body=f"## Modified Files\n- {py_file} (line 140-179) [edited]\n",
        model="claude-sonnet-4-6",
    )
    assert "## Working File Ranges" in hints
    assert "Read(offset=100, limit=120)" in hints

    # Layer 2: first post-compact whole-file Read is steered ONCE with exact working range
    steered = prr.check_pretool_read(
        snap, session_id=sid, file_path=str(py_file), offset=0, limit=0, mode="soft_block", tool_use_id="tu_full_1"
    )
    assert steered is not None
    assert steered["strategy"] == "working_range"
    assert "Read(offset=100, limit=120)" in steered["context"]
    assert "Re-issue Read" in steered["context"]

    # Idempotency: replaying exact same tool_use_id does NOT transition STEERED_ONCE -> INSISTED_FULL
    replay = prr.check_pretool_read(
        snap, session_id=sid, file_path=str(py_file), offset=0, limit=0, mode="soft_block", tool_use_id="tu_full_1"
    )
    assert replay is None
    pk = prr.path_key_for(str(py_file))
    assert prr.read_ledger(snap, sid)["files"][pk]["file_state"] == prr.FILE_STEERED_ONCE

    # Model follows guidance -> ranged Read is NEVER blocked, transitions to RANGED_FOLLOWED
    ranged = prr.check_pretool_read(
        snap, session_id=sid, file_path=str(py_file), offset=100, limit=120, mode="soft_block", tool_use_id="tu_rng_1"
    )
    assert ranged is None
    entry = prr.read_ledger(snap, sid)["files"][pk]
    assert entry["file_state"] == prr.FILE_RANGED_FOLLOWED
    assert entry["via"] == "pretool_steer"
    assert entry["ranged_calls"] == 1
    assert 0 < entry["cumulative_ranged_tokens"] < entry["tokens_est"]


def test_quality_guarantees_insist_change_widen_and_small_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(prr.ENV_STEER_MODE_KEY, "on")
    snap = tmp_path / "snap"
    sid = "sess-prr-quality-002"

    f_insist = _make_large_py(tmp_path / "insist_target.py", 420)
    f_change = _make_large_py(tmp_path / "changed_target.py", 420)
    f_widen = _make_large_py(tmp_path / "widen_target.py", 420)
    f_small = tmp_path / "tiny.py"
    f_small.write_text("def tiny():\n    return 42\n", encoding="utf-8")
    f_log = _make_large_log(tmp_path / "giant.log", 650)

    entries = {}
    for p, rng in (
        (f_insist, [[120, 30]]),
        (f_change, [[120, 30]]),
        (f_widen, [[120, 30]]),
        (f_small, [[0, 0]]),
        (f_log, [[0, 0]]),
    ):
        st = os.stat(p)
        entries[str(p)] = {
            "mtime_ns": st.st_mtime_ns,
            "size_bytes": st.st_size,
            "tokens_est": prr._estimate_tokens_from_bytes(st.st_size),
            "ranges_seen": rng,
            "last_access": time.time(),
        }
    prr.snapshot_from_store(snap, sid, _FakeStore(entries))

    # 1. Insistent model: 1st whole Read steered -> 2nd whole Read ALWAYS ALLOWED!
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_insist), offset=0, limit=0, mode="soft_block", tool_use_id="t1") is not None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_insist), offset=0, limit=0, mode="soft_block", tool_use_id="t2") is None
    assert prr.read_ledger(snap, sid)["files"][prr.path_key_for(str(f_insist))]["file_state"] == prr.FILE_INSISTED_FULL
    # 3rd whole Read ALSO allowed (never steers again in this epoch)
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_insist), offset=0, limit=0, mode="soft_block", tool_use_id="t3") is None

    # 2. Changed file: modified on disk -> ALWAYS ALLOWED immediately!
    f_change.write_text(f_change.read_text(encoding="utf-8") + "\n# modified post-compact\n", encoding="utf-8")
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_change), offset=0, limit=0, mode="soft_block", tool_use_id="tc1") is None
    assert prr.read_ledger(snap, sid)["files"][prr.path_key_for(str(f_change))]["file_state"] == prr.FILE_PASSTHROUGH_CHANGED

    # 3. Widen after ranged Read: steered -> ranged Read -> full Read -> ALWAYS ALLOWED & marked WIDENED_FULL (zero credit!)
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_widen), offset=0, limit=0, mode="soft_block", tool_use_id="tw1") is not None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_widen), offset=80, limit=110, mode="soft_block", tool_use_id="tw2") is None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_widen), offset=0, limit=0, mode="soft_block", tool_use_id="tw3") is None
    assert prr.read_ledger(snap, sid)["files"][prr.path_key_for(str(f_widen))]["file_state"] == prr.FILE_WIDENED_FULL

    # 4. Small file: NEVER steered (avoids extra-turn net loss!)
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_small), offset=0, limit=0, mode="soft_block", tool_use_id="ts1") is None
    assert prr.read_ledger(snap, sid)["files"][prr.path_key_for(str(f_small))]["file_state"] == prr.FILE_PASSTHROUGH_SMALL

    # 5. Range-less non-code file (no working range, no code outline): NEVER steered blindly!
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_log), offset=0, limit=0, mode="soft_block", tool_use_id="tl1") is None
    assert prr.read_ledger(snap, sid)["files"][prr.path_key_for(str(f_log))]["file_state"] == prr.FILE_PASSTHROUGH_SMALL


def test_state_machine_vacuously_true_transitions_crash_and_redaction(tmp_path: Path) -> None:
    snap = tmp_path / "snap"
    sid = "sess-prr-sm-003"

    # Illegal transitions & generation rollback MUST raise InvalidTransitionError
    with pytest.raises(prr.InvalidTransitionError):
        prr.validate_session_transition(prr.SESSION_ACTIVE, prr.SESSION_ABSENT, 1, 2)
    with pytest.raises(prr.InvalidTransitionError):
        prr.validate_session_transition(prr.SESSION_ACTIVE, prr.SESSION_ACTIVE, 3, 3)
    with pytest.raises(prr.InvalidTransitionError):
        prr.validate_file_transition(prr.FILE_INSISTED_FULL, prr.FILE_STEERED_ONCE)
    with pytest.raises(prr.InvalidTransitionError):
        prr.validate_file_transition(prr.FILE_RESOLVED_ESTIMATED, prr.FILE_ELIGIBLE)

    # ABSENT state
    assert prr.read_ledger(snap, sid)["state"] == prr.SESSION_ABSENT

    # Crash / corrupt / symlink -> FAILED_CLOSED and fail-open on PreToolUse(Read)
    target = prr.state_path_for(snap, sid)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{corrupt truncated json", encoding="utf-8")
    assert prr.read_ledger(snap, sid)["state"] == prr.SESSION_FAILED_CLOSED
    f_py = _make_large_py(tmp_path / "recover.py", 420)
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_py), offset=0, limit=0, mode="soft_block") is None

    # Symlink -> FAILED_CLOSED
    target.unlink()
    other = tmp_path / "other.json"
    other.write_text("{}", encoding="utf-8")
    target.symlink_to(other)
    assert prr.read_ledger(snap, sid)["state"] == prr.SESSION_FAILED_CLOSED
    target.unlink()

    # Redaction before disk: secret token in path MUST NOT appear in state JSON
    secret_tok = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    secret_dir = tmp_path / f"dir_{secret_tok}"
    secret_dir.mkdir(parents=True, exist_ok=True)
    secret_file = _make_large_py(secret_dir / "module.py", 420)
    st = os.stat(secret_file)
    prr.snapshot_from_store(
        snap, sid,
        _FakeStore({str(secret_file): {"mtime_ns": st.st_mtime_ns, "size_bytes": st.st_size, "tokens_est": 9000, "ranges_seen": [[0, 0]], "last_access": time.time()}}),
    )
    raw_disk = target.read_text(encoding="utf-8")
    assert secret_tok not in raw_disk
    assert "def compute_block_1" not in raw_disk  # zero file content on disk!


def test_concurrency_monotonic_generation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prr.hook_state_markers, "_WINDOWS_WAIT_S", 60)  # six in a row on a busy runner
    monkeypatch.setenv(prr.ENV_STEER_MODE_KEY, "on")
    snap = tmp_path / "snap"
    sid = "sess-prr-conc-004"
    files = [_make_large_py(tmp_path / f"mod_{i}.py", 420) for i in range(6)]
    entries = {}
    for f in files:
        st = os.stat(f)
        entries[str(f)] = {
            "mtime_ns": st.st_mtime_ns, "size_bytes": st.st_size,
            "tokens_est": prr._estimate_tokens_from_bytes(st.st_size),
            "ranges_seen": [[100, 30]], "last_access": time.time(),
        }
    prr.snapshot_from_store(snap, sid, _FakeStore(entries))

    def _worker(idx: int):
        return prr.check_pretool_read(
            snap, session_id=sid, file_path=str(files[idx]), offset=0, limit=0,
            mode="soft_block", tool_use_id=f"conc_{idx}",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(_worker, range(6)))

    assert all(r is not None for r in results)
    final = prr.read_ledger(snap, sid)
    assert final["state"] == prr.SESSION_ACTIVE
    assert final["generation"] == 1 + 6


def test_savings_resolution_estimated_tier_honest_zero_on_widen_and_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(prr.ENV_STEER_MODE_KEY, "on")
    snap = tmp_path / "snap"
    proj_dir = tmp_path / "projects"
    sid = "sess-prr-save-005"
    facade = _FakeFacade()
    conn = _init_trends_db(tmp_path / "trends.db")

    # Before any events: never fabricates!
    empty_sum = prrs.summarize_from_db(facade, conn, "2020-01-01")
    assert empty_sum["status"] == "not_measured"
    assert empty_sum["cost_saved_usd"] is None
    assert empty_sum["display_value"] == "not measured yet"
    assert empty_sum["tier"] == "estimated"

    f_hit = _make_large_py(tmp_path / "hit.py", 420)
    f_widened = _make_large_py(tmp_path / "widened.py", 420)
    f_insisted = _make_large_py(tmp_path / "insisted.py", 420)
    entries = {}
    for p in (f_hit, f_widened, f_insisted):
        st = os.stat(p)
        entries[str(p)] = {
            "mtime_ns": st.st_mtime_ns, "size_bytes": st.st_size,
            "tokens_est": prr._estimate_tokens_from_bytes(st.st_size),
            "ranges_seen": [[100, 30]], "last_access": time.time(),
        }

    # Write a synthetic post-compact transcript with 6 turns, all after the guided reads below
    at = lambda s: datetime.fromtimestamp(t_now + s, tz=timezone.utc).isoformat()  # noqa: E731
    t_now = time.time()
    tp = proj_dir / "p1" / f"{sid}.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    t_rows = [
        {"type": "system", "subtype": "compact_boundary", "uuid": "cb_save", "timestamp": at(-1)},
        {"type": "assistant", "requestId": "req_1", "timestamp": at(60),
         "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 100, "cache_creation_input_tokens": 25000, "cache_read_input_tokens": 0}}},
    ]
    for i in range(2, 7):
        t_rows.append({
            "type": "assistant", "requestId": f"req_{i}", "timestamp": at(60 + i * 10),
            "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 50, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 25000}},
        })
    tp.write_text("\n".join(json.dumps(r) for r in t_rows) + "\n", encoding="utf-8")

    prr.snapshot_from_store(snap, sid, _FakeStore(entries), transcript_path=tp, now_iso=at(0))

    # hit: steered -> ranged Read (wins!)
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_hit), offset=0, limit=0, mode="soft_block", tool_use_id="h1") is not None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_hit), offset=60, limit=110, mode="soft_block", tool_use_id="h2") is None

    # widened: steered -> ranged Read -> full Read (earns nothing and cost one request)
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_widened), offset=0, limit=0, mode="soft_block", tool_use_id="w1") is not None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_widened), offset=60, limit=110, mode="soft_block", tool_use_id="w2") is None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_widened), offset=0, limit=0, mode="soft_block", tool_use_id="w3") is None

    # insisted: steered -> immediate full Read (earns nothing and cost one request)
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_insisted), offset=0, limit=0, mode="soft_block", tool_use_id="i1") is not None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(f_insisted), offset=0, limit=0, mode="soft_block", tool_use_id="i2") is None

    res1 = prrs.resolve(facade, snapshot_dir=snap, projects_dir=proj_dir, conn=conn, now=t_now + 900)
    assert res1["inserted"] == 3
    assert res1["resolved_estimated"] == 1
    assert res1["resolved_zero"] == 2

    # Idempotency: second resolve writes ZERO additional rows
    res2 = prrs.resolve(facade, snapshot_dir=snap, projects_dir=proj_dir, conn=conn)
    assert res2["inserted"] == 0

    rows = conn.execute("SELECT event_type, tokens_saved, cost_saved_usd, detail FROM savings_events "
                        "ORDER BY cost_saved_usd DESC").fetchall()
    assert len(rows) == 3
    for lost in rows[1:]:  # the two stops that saved nothing are booked as what they cost
        assert lost[1] == 0
        assert lost[2] == pytest.approx(-json.loads(lost[3])["overhead_usd"]) and lost[2] < 0.0
    assert rows[0][0] == prr.EVENT_TYPE
    assert rows[0][1] > 0
    assert rows[0][2] > 0.0
    detail = json.loads(rows[0][3])
    assert detail["tier"] == "estimated"
    assert detail["overhead_usd"] > 0.0  # extra-turn overhead deducted!

    # Final state check (vacuously true: hit -> RESOLVED_ESTIMATED, widened & insisted -> RESOLVED_ZERO)
    final_files = prr.read_ledger(snap, sid)["files"]
    assert final_files[prr.path_key_for(str(f_hit))]["file_state"] == prr.FILE_RESOLVED_ESTIMATED
    assert final_files[prr.path_key_for(str(f_widened))]["file_state"] == prr.FILE_RESOLVED_ZERO
    assert final_files[prr.path_key_for(str(f_insisted))]["file_state"] == prr.FILE_RESOLVED_ZERO

    # Summary & pilot formatting
    summary = prrs.summarize_from_db(facade, conn, "2020-01-01")
    assert summary["status"] == "ok"
    assert summary["tier"] == "estimated"
    assert summary["events"] == 3
    assert summary["cost_saved_usd"] == pytest.approx(sum(r[2] for r in rows), abs=1e-4)
    assert "[estimated]" in summary["display_value"]
    pilot = prrs.pilot_entry({prr.SUMMARY_KEY: summary})
    assert "Post-compact re-read guide:" in prrs.format_pilot_line(pilot)
    assert "[estimated]" in prrs.format_pilot_line(pilot)
    conn.close()


def test_dashboard_lever_savings_js_renders_postcompact_reread_line() -> None:
    js_src = (ASSETS / "lever_savings.js").read_text(encoding="utf-8")
    assert "postcompact_reread" in js_src
    assert "Post-compact re-read guide" in js_src

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    script = (
        "function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;');}\n"
        + js_src
        + "\n"
        "const htmlOk = leverSavingsHtml({savings:{lever_savings:{}, postcompact_reread_savings:{status:'ok',tier:'estimated',label:'Post-compact re-read guide',cost_saved_usd:1.45,tokens_saved:42000,events:3}}});\n"
        "const htmlEmpty = leverSavingsHtml({savings:{lever_savings:{}, postcompact_reread_savings:{status:'not_measured',tier:'estimated',label:'Post-compact re-read guide',cost_saved_usd:null,tokens_saved:0,events:0}}});\n"
        "const rows = leverEstimatedRows({postcompact_reread_savings:{label:'Post-compact re-read guide',tokens_saved:42000}}, {postcompact_reread_savings:1.45}, Number);\n"
        "console.log(JSON.stringify({htmlOk, htmlEmpty, rows}));\n"
    )
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert 'data-lever="postcompact_reread"' in out["htmlOk"]
    assert "$1.45" in out["htmlOk"]
    assert "[estimated]" in out["htmlOk"]
    assert "not measured yet" in out["htmlEmpty"]
    assert any(r["key"] == "postcompact_reread_savings" and r["on"] is True for r in out["rows"])


def test_read_cache_hook_end_to_end_compaction_steer_and_insist(tmp_path: Path) -> None:
    """Subprocess test of read_cache.py across PreCompact --clear and post-compact PreToolUse(Read)."""
    snap = tmp_path / "snap"
    snap.mkdir(parents=True)
    sid = "11111111-2222-3333-4444-555555555555"
    py_file = _make_large_py(tmp_path / "service_core.py", 420)
    env = dict(os.environ)
    env["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap)
    env[prr.ENV_STEER_MODE_KEY] = "on"
    env["TOKEN_OPTIMIZER_FIRST_READ_SHADOW"] = "0"
    env["TOKEN_OPTIMIZER_FIRST_READ_ACTIVE"] = "0"
    env["HOME"] = str(tmp_path)

    def _run_rc(args, payload):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "read_cache.py"), *args],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    # 1. Pre-compact Read (ranged) + confirm delivery into SessionStore
    r1 = _run_rc(["--quiet"], {
        "hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Read",
        "tool_use_id": "pre_1", "tool_input": {"file_path": str(py_file), "offset": 120, "limit": 35},
    })
    assert r1.returncode == 0
    slice_text = "\n".join(py_file.read_text(encoding="utf-8").splitlines()[119:154])
    p1 = _run_rc(["--quiet"], {
        "hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Read",
        "tool_use_id": "pre_1", "tool_input": {"file_path": str(py_file), "offset": 120, "limit": 35},
        "tool_response": slice_text,
    })
    assert p1.returncode == 0

    # 2. PreCompact --clear snapshots file_reads into postcompact-reread BEFORE clearing!
    c1 = _run_rc(["--clear", "--quiet"], {"hook_event_name": "PreCompact", "session_id": sid})
    assert c1.returncode == 0
    assert prr.has_active_ledger(snap, sid)

    # 3. SessionStart --clear-compacted preserves snapshot (does not overwrite with empty!)
    c2 = _run_rc(["--clear-compacted", "--quiet"], {"hook_event_name": "SessionStart", "session_id": sid})
    assert c2.returncode == 0
    assert len(prr.read_ledger(snap, sid)["files"]) == 1

    # 4. Post-compact whole-file Read -> STEERED ONCE with exact working range!
    post1 = _run_rc(["--quiet"], {
        "hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Read",
        "tool_use_id": "post_1", "tool_input": {"file_path": str(py_file)},
    })
    assert post1.returncode == 0
    resp1 = json.loads(post1.stdout)
    assert resp1["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Read(offset=80, limit=115)" in resp1["hookSpecificOutput"]["additionalContext"]

    # 5. Model insists on whole-file Read -> ALWAYS ALLOWED (empty stdout)!
    post2 = _run_rc(["--quiet"], {
        "hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Read",
        "tool_use_id": "post_2", "tool_input": {"file_path": str(py_file)},
    })
    assert post2.returncode == 0
    assert post2.stdout.strip() == ""
