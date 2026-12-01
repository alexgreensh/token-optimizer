"""A credential inside a file path never reaches text that is stored for display, shown or injected.

Path columns used as lookup keys stay raw on purpose (a changed key is a missed
re-read), so this covers everything that leaves them, plus the re-read itself.

Secrets are assembled at runtime (push protection scans test files).
Run: python3 -m pytest tests/test_path_privacy.py -q
"""
import io
import json
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import redirect_stdout
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_read_cache_first_read_retarget import SESSION, _run_read_cache  # noqa: E402

AWS = "AKIA" + "Q7ZK3M9XW2PL5RTV"
GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
URL_PW = "hunter2" + "pwQ9"
SECRETS = (AWS, GH, URL_PW)
PATHS = [f"/Users/a/{AWS}/x.py", f"/Users/a/{GH}/x.py", f"/srv/https://bob:{URL_PW}@host.io/x.py"]
NORMAL = "/Users/alex/proj/skills/password_reset/app.py"
FILLER = "ok line about the build\n" * 400


def _clean(text):
    assert not [s for s in SECRETS if s in str(text)], "credential leaked: %r" % text


@pytest.fixture
def store():
    import session_store
    made = session_store.SessionStore("path-privacy-" + uuid.uuid4().hex)  # under the suite's guarded home
    yield made
    made.close()


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("line", ["see {}\n", "TypeError: failed in {}\n", "WARN old file {}\n"])
def test_tool_summary_holds_no_path_secret(path, line):
    import context_intel
    _clean(context_intel._summarize_output("Bash", line.format(path) + FILLER))


@pytest.mark.parametrize("pad", [60, 90, 105, 115])
def test_a_secret_cut_by_the_path_length_limit_is_not_left_as_a_prefix(pad):
    # _PATH_RE stops after 121 characters; redacting afterwards would miss the cut key.
    import context_intel
    out = context_intel._summarize_output("Bash", "see /" + "d" * pad + "/" + GH + "/x.py\n" + FILLER)
    assert "ghp_" not in out


def test_normal_summary_is_byte_identical():
    import context_intel
    text = f"see {NORMAL}\nTypeError: failed in {NORMAL}\n" + FILLER
    # Lines: 2 + 400 = 402. Chars: 46+5 for "see ...\n" etc. are counted by len() below.
    assert context_intel._summarize_output("Bash", text) == (
        f"Bash: 402 lines, {len(text)} chars\nFiles: {NORMAL}\nERR: TypeError in {NORMAL}")


def test_summary_without_a_working_redactor_stores_counts_only(monkeypatch):
    import context_intel
    import credential_patterns

    def refuse(*_a, **_k):
        raise credential_patterns.RedactionConfigError("broken")
    monkeypatch.setattr(credential_patterns, "redact_credentials", refuse)
    out = context_intel._summarize_output("Bash", f"see {NORMAL}\nTypeError in {NORMAL}\n" + FILLER)
    assert NORMAL not in out and out.startswith("Bash: 402 lines")


def test_rows_stored_before_the_fix_are_redacted_on_read_not_rewritten(store):
    store.insert_intel_event("Bash", "t1", "Bash: 1 lines\nFiles: " + PATHS[0], 9000)
    rows = store.get_intel_events()
    assert len(rows) == 1 and rows[0]["summary"].startswith("Bash: 1 lines\nFiles: /Users/a/")
    _clean(rows)
    raw = store._connect().execute("SELECT summary FROM context_intel_events").fetchone()[0]
    assert AWS in raw  # the stored row itself is untouched


def _guidance(measure, store, monkeypatch):
    monkeypatch.setattr(measure, "_open_work_signals", lambda _sid: ([], set(), []))
    out = io.StringIO()
    with redirect_stdout(out):
        measure.dynamic_compact_instructions(store.session_id)
    return out.getvalue()


def _entry(reads):
    return {"mtime_ns": 1, "size_bytes": 9, "tokens_est": 900, "read_count": reads, "last_access": time.time(),
            "ranges_seen": [[0, 0]], "content_hash": "h"}


@pytest.mark.parametrize("path", PATHS)
def test_compaction_guidance_injects_no_path_secret(store, monkeypatch, path):
    import measure
    store.upsert_file_entry(path, _entry(3))
    store.insert_intel_event("Bash", "t1", "Bash: 1 lines\nERR: TypeError in " + path, 9000)
    text = _guidance(measure, store, monkeypatch)
    assert "PRESERVE - Open work" in text and "ACTIVE ERRORS" in text
    _clean(text)
    _clean(store.get_meta("compact_anchor"))


def test_compaction_guidance_keeps_a_normal_path(store, monkeypatch):
    import measure
    store.upsert_file_entry(NORMAL, _entry(3))
    assert f"  - {NORMAL} (read 3x)\n" in _guidance(measure, store, monkeypatch)


def test_file_entry_key_still_matches(store):
    for path in PATHS + [NORMAL]:
        store.upsert_file_entry(path, _entry(2))
        store.upsert_cached_content(path, "body", "hash")
        assert store.get_file_entry(path)["read_count"] == 2
        assert store.get_cached_content(path)["content"] == "body"


def _hook_env(tmp_path, **extra):
    return {"HOME": str(tmp_path / "home"), "TOKEN_OPTIMIZER_READ_CACHE_MODE": "block", **extra}


def _read(tmp_path, f, tid):
    return _run_read_cache(tmp_path, {
        "tool_name": "Read", "tool_input": {"file_path": str(f)}, "tool_use_id": tid,
        "session_id": SESSION, "agent_id": SESSION}, extra_env=_hook_env(tmp_path))


def _reread(tmp_path, f):
    f.parent.mkdir(parents=True)
    f.write_text("value = 1\n" * 60, encoding="utf-8")
    runs = [_read(tmp_path, f, "toolu_%d" % n) for n in range(2)]
    assert all(r.returncode == 0 for r in runs), [r.stderr for r in runs]
    logs = [json.loads(line) for p in tmp_path.rglob("decisions/*.jsonl") for line in p.read_text().splitlines()]
    return runs, logs


@pytest.mark.parametrize("name", [AWS, GH])
def test_reread_of_a_secret_path_still_hits_and_shows_nothing(tmp_path, name):
    f = tmp_path / name / (name + ".py")
    runs, logs = _reread(tmp_path, f)
    assert [row["decision"] for row in logs][-1] == "block", logs  # the key still matched
    _clean([r.stdout for r in runs])
    _clean([r.stderr for r in runs])
    _clean(logs)
    for db in tmp_path.rglob("trends.db"):
        conn = sqlite3.connect(str(db))
        _clean(conn.execute("SELECT detail FROM savings_events").fetchall())
        conn.close()


def test_reread_of_a_normal_path_is_logged_unchanged(tmp_path):
    f = tmp_path / "plain" / "app.py"
    _runs, logs = _reread(tmp_path, f)
    assert logs[-1]["decision"] == "block"
    assert {row["file"] for row in logs} == {str(f.resolve())}


@pytest.mark.parametrize("path", PATHS)
def test_reread_loop_paths_hold_no_secret(path):
    import measure
    reads = [(n, path, "") for n in range(3)]
    data = measure.detect_reread_loops({"reads": reads})
    assert data["count"] == 1
    assert list(data["reread_paths"]) == [path]  # the counting key is unchanged
    quality = measure.compute_quality_score(dict(
        reads=reads, writes=[], tool_results=[], messages=[(0, "user", 5, False)], system_reminders=[],
        agent_dispatches=[], compactions=0, decisions=[]))
    shown = quality["breakdown"]["reread_loops"]
    assert shown["count"] == 1 and len(shown["paths"]) == 1
    _clean(quality)


@pytest.mark.parametrize("path", PATHS + [NORMAL])
def test_big_file_preview_names_no_secret(path):
    import big_noncode_read
    log = "".join("2026-12-01 10:00:%02d INFO request %d done in %d ms\n" % (n % 60, n, n * 7) for n in range(4000))
    result = big_noncode_read.build_big_noncode_preview(path, log, kind="log")
    assert result is not None
    _clean(result)
    if path == NORMAL:
        assert f'Read(file_path="{NORMAL}", offset=' in json.dumps(result).replace('\\"', '"')


def test_cursor_log_row_holds_no_path_secret(tmp_path, monkeypatch):
    import cursor_read_cache
    monkeypatch.setattr(cursor_read_cache, "_load_store", lambda _sid: {"files": {}})
    monkeypatch.setattr(cursor_read_cache, "_save_store", lambda *_a, **_k: None, raising=False)
    row = cursor_read_cache._evaluate_locked({"agent_id": "a"}, "s", "/x/" + GH, "d", 9, None, "block", "o")
    _clean(row["observed"])


def test_redactor_missing_withholds_the_path():
    code = ("import sys; sys.path.insert(0, sys.argv[1]); sys.modules['credential_patterns'] = None\n"
            "import path_privacy; print(path_privacy.safe_path('/a/b.py'), path_privacy.redacted('/a/b.py'))")
    run = subprocess.run([sys.executable, "-c", code, str(SCRIPTS)], capture_output=True, text=True, timeout=30)
    assert run.stdout.strip() == "[path withheld] None", run.stderr


def test_no_module_rebinds_the_imported_helper():
    # A local list named like the helper made the periphery code call a list, and
    # its fail-open hid that: the feature went off with no error.
    import ast
    users = [p for p in SCRIPTS.rglob("*.py") if "from path_privacy import" in p.read_text(encoding="utf-8")]
    # 6 (read_cache, delta_serve, big_noncode_read, cursor_read_cache, codemap_ledger, codemap_reread)
    # + 4 (structure_map, pipe_file_compress, reset_epoch, _measure/periphery_exposure) = 10
    assert len(users) == 10
    for path in users:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            assert not (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == "safe_path"), path
            assert not (isinstance(node, ast.arg) and node.arg == "safe_path"), path


def _details(tmp_path, event):
    found = []
    for db in tmp_path.rglob("trends.db"):
        conn = sqlite3.connect(str(db))
        found += conn.execute("SELECT detail FROM savings_events WHERE event_type=?", (event,)).fetchall()
        conn.close()
    return found


def _named_file(tmp_path, name, text="value = 1\n" * 60):
    f = tmp_path / name / (name + ".py")
    f.parent.mkdir()
    f.write_text(text, encoding="utf-8")
    return f


NAMES = [AWS, GH, "plain"]


@pytest.mark.parametrize("name", NAMES)
def test_contextignore_shows_no_secret(tmp_path, monkeypatch, name):
    f = _named_file(tmp_path, name)
    (tmp_path / ".contextignore").write_text("*.py\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    run = _read(tmp_path, f, "toolu_1")
    details = _details(tmp_path, "contextignore_block")
    assert "Blocked by .contextignore" in run.stderr and len(details) == 1
    _clean([run.stdout, run.stderr, details])
    assert name != "plain" or (details == [("plain.py",)] and str(f.resolve()) in run.stderr)


@pytest.mark.parametrize("name", NAMES)
def test_hint_follow_shows_no_secret_and_still_matches(tmp_path, name):
    from session_store import SessionStore
    f = _named_file(tmp_path, name)
    made = SessionStore(SESSION, snapshot_dir=tmp_path)
    made.record_hint_serve([str(f.resolve())])
    made.close()
    _read(tmp_path, f, "toolu_1")
    details = _details(tmp_path, "hint_followed")
    assert len(details) == 1  # the raw hint key still matched
    _clean(details)
    assert name != "plain" or details == [("hint->read: plain.py",)]


@pytest.mark.parametrize("name", NAMES)
def test_delta_reread_shows_no_secret_and_still_matches(tmp_path, name):
    lines = ["value_%d = %d" % (n, n) for n in range(400)]
    f = _named_file(tmp_path, name, "\n".join(lines) + "\n")
    runs = []
    for tid in ("toolu_1", "toolu_2"):
        runs.append(_run_read_cache(tmp_path, {
            "tool_name": "Read", "tool_input": {"file_path": str(f)}, "tool_use_id": tid,
            "session_id": SESSION, "agent_id": SESSION},
            extra_env=_hook_env(tmp_path, TOKEN_OPTIMIZER_READ_CACHE_DELTA="1")))
        lines[3] = "value_3 = 999"
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert "Delta mode" in runs[1].stderr, runs[1].stderr
    _clean([(r.stdout, r.stderr) for r in runs])
    _clean(_details(tmp_path, "delta_read"))
    assert name != "plain" or ("Delta mode: %s " % f.resolve()) in runs[1].stderr


@pytest.mark.parametrize("name", NAMES)
def test_reread_debit_names_no_secret(monkeypatch, name):
    import compression_log
    import delta_serve
    logged, saved = [], []
    monkeypatch.setattr(compression_log, "log_compression_event", lambda **kw: logged.append(kw))
    delta_serve.emit_reread_debit(entry={"delta_debit_tokens": 7}, file_path="/a/%s/%s.py" % (name, name),
                                  session_id=SESSION, log_savings_fn=lambda *a: saved.append(a))
    assert len(saved) == 1 and len(logged) == 1
    _clean([saved, logged])
    assert name != "plain" or (saved[0][3] == "plain.py: full reread after delta"
                               and logged[0]["command_pattern"] == "Read:plain.py")


@pytest.mark.parametrize("name", NAMES)
def test_cursor_fallback_reason_names_no_secret(monkeypatch, name):
    import cursor_read_cache
    monkeypatch.setitem(sys.modules, "read_cache", None)  # its import fails
    text = cursor_read_cache._reason_message("/a/%s/%s.py" % (name, name))
    _clean(text)
    assert name != "plain" or text == "[Token Optimizer] plain.py is unchanged (already read this session)."


@pytest.mark.parametrize("kind", ["lockfile", "log", "csv", "jsonl", "generated", "minified"])
@pytest.mark.parametrize("name", NAMES)
def test_big_file_preview_body_names_no_secret(kind, name):
    import big_noncode_read
    body = "".join('{"id": %d, "v": "row, %d"}\n' % (n, n) for n in range(4000))
    made = big_noncode_read.build_big_noncode_preview("/a/%s/%s.log" % (name, name), body, kind=kind)
    assert made
    _clean(str(made).lower().replace("ghp_a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8", GH).replace(AWS.lower(), AWS))
    assert name != "plain" or "plain.log" in str(made)
