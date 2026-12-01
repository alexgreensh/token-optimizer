#!/usr/bin/env python3
"""JCode adapter tests (issue #304).

Fixtures in tests/fixtures/jcode/ are SOURCE-DERIVED, not recorded from a live
jcode run: they follow jcode's serde types and hook code at commit fad78080
and every token count in them is a synthetic test value (see the README there).

Run: python3 -m pytest tests/test_jcode_adapter.py -v
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
FIX = REPO / "tests" / "fixtures" / "jcode"
sys.path.insert(0, str(SCRIPTS))

import jcode_doctor  # noqa: E402
import jcode_hook_bridge as bridge  # noqa: E402
import jcode_install as inst  # noqa: E402
import jcode_session as sess  # noqa: E402
import jcode_state as state  # noqa: E402


def _env(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))["env"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    jhome = tmp_path / ".jcode"
    jhome.mkdir()
    monkeypatch.setenv("JCODE_HOME", str(jhome))
    monkeypatch.delenv("TOKEN_OPTIMIZER_JCODE_HOME", raising=False)
    for key in list(os.environ):
        if key.startswith("JCODE_HOOK"):
            monkeypatch.delenv(key, raising=False)
    # Hosted CI runs a world-writable toolcache python, which the installer
    # rightly refuses. Offer the system python; it still has to pass the check.
    if os.name == "posix" and os.path.exists("/usr/bin/python3"):
        monkeypatch.setenv("TOKEN_OPTIMIZER_PYTHON", "/usr/bin/python3")
    return jhome


def parse_hook_command(raw):
    """Python port of jcode's parse_hook_command (lib_hook_commands.rs @ fad78080)."""
    parts, cur, quote, esc, started = [], "", None, False, False
    for ch in raw:
        if esc:
            cur += ch; started = True; esc = False; continue
        if quote:
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"':
                esc = True
            else:
                cur += ch; started = True
            continue
        if ch == "\\":
            esc = True; started = True
        elif ch in "'\"":
            quote = ch; started = True
        elif ch.isspace():
            if started:
                parts.append(cur); cur = ""; started = False
        else:
            cur += ch; started = True
    assert not esc and quote is None
    if started:
        parts.append(cur)
    return parts


# --- turn_end ledger -------------------------------------------------------

def test_turn_record_keeps_exactly_jcodes_token_fields():
    row = state.turn_record(_env("turn_end_anthropic.json"), now=1.0)
    assert row["usage"] == {"prompt_tokens": 24500, "input_tokens": 500, "output_tokens": 210,
                            "cache_read_tokens": 23000, "cache_write_tokens": 1000}
    assert row["session_id"] == "session_fox_1764547200000_42"
    assert row["status"] == "ok" and row["duration_ms"] == 5400
    # Assistant text and error text are user data: never stored.
    assert "Done." not in json.dumps(row)


def test_missing_cache_field_is_omitted_not_zero():
    usage = state.turn_record(_env("turn_end_openai.json"))["usage"]
    assert "cache_write_tokens" not in usage
    assert usage["cache_read_tokens"] == 6000


def test_turn_without_usage_has_no_usage_block():
    row = state.turn_record(_env("turn_end_error_no_usage.json"))
    assert row["status"] == "error" and "usage" not in row
    assert "connection refused" not in json.dumps(row)


def test_payload_fallback_and_truncated_payload():
    env = _env("turn_end_anthropic.json")
    payload_only = {"JCODE_HOOK_PAYLOAD": env["JCODE_HOOK_PAYLOAD"]}
    row = state.turn_record(payload_only, bridge._payload(payload_only))
    assert row["usage"]["input_tokens"] == 500 and row["session_id"].startswith("session_fox")
    cut = {"JCODE_HOOK_PAYLOAD": env["JCODE_HOOK_PAYLOAD"][:40]}
    assert bridge._payload(cut) == {}
    assert "usage" not in state.turn_record(cut, bridge._payload(cut))


@pytest.mark.parametrize("bad", ["-5", "1e3", "abc", "", " ", "12.0", "99999999999999999999"])
def test_malformed_counts_are_dropped_never_guessed(bad):
    env = {"JCODE_HOOK_INPUT_TOKENS": bad, "JCODE_HOOK_OUTPUT_TOKENS": "3",
           "JCODE_HOOK_CACHE_READ_TOKENS": bad}
    assert "usage" not in state.turn_record(env)


def test_ledger_summary_reports_optional_field_coverage():
    rows = [state.turn_record(_env(n), now=100.0 + i) for i, n in enumerate(
        ("turn_end_anthropic.json", "turn_end_openai.json", "turn_end_error_no_usage.json"))]
    s = state.summarize_ledger(rows)
    assert (s["turns"], s["turns_with_usage"], s["turns_error"], s["sessions"]) == (3, 2, 1, 2)
    assert (s["input_tokens"], s["output_tokens"]) == (8500, 250)
    assert (s["cache_read_tokens"], s["cache_read_turns"]) == (29000, 2)
    assert (s["cache_write_tokens"], s["cache_write_turns"]) == (1000, 1)
    assert state.summarize_ledger(rows, since_ts=101.5)["turns"] == 1


# --- bridge ---------------------------------------------------------------

def test_bridge_writes_ledger_and_events(home):
    assert bridge.handle("turn_end", _env("turn_end_anthropic.json"))
    assert bridge.handle("session_start", {"JCODE_HOOK_SESSION_ID": "s_abc", "JCODE_HOOK_SOURCE": "resume"})
    rows = state.ledger_rows(home)
    assert len(rows) == 1 and rows[0]["usage"]["output_tokens"] == 210
    events = state.read_jsonl(state.data_dir(home) / state.EVENTS_NAME)
    assert events[0]["event"] == "session_start" and events[0]["source"] == "resume"
    if os.name == "posix":
        assert (state.data_dir(home) / state.LEDGER_NAME).stat().st_mode & 0o077 == 0


def test_bridge_ignores_mismatched_or_unknown_event(home, monkeypatch):
    monkeypatch.setenv("JCODE_HOOK_EVENT", "session_end")
    assert bridge.main(["turn_end"]) == 0
    assert bridge.main(["pre_tool"]) == 0
    assert bridge.main([]) == 0
    assert state.ledger_rows(home) == []


def test_bridge_source_never_exits_nonzero_or_spawns():
    import re
    src = (SCRIPTS / "jcode_hook_bridge.py").read_text(encoding="utf-8")
    hook_src = re.split(r"\nif __name__ ==", src)[0]
    assert not re.search(r"sys\.exit\(\s*[1-9]", hook_src)
    assert not re.search(r"return\s+[1-9]", hook_src)
    assert "subprocess" not in src and "socket" not in src and "urllib" not in src


def test_bridge_never_fails_when_data_dir_unwritable(home):
    (home / "token-optimizer").write_text("a file, not a dir")
    assert bridge.handle("turn_end", _env("turn_end_anthropic.json")) is False
    assert bridge.main(["turn_end"]) == 0


def test_installed_bridge_runs_as_jcode_runs_it(home, tmp_path):
    """Install, then execute the configured command the way jcode does:
    parse_hook_command -> argv, no shell, JCODE_HOOK_* env, stdio null."""
    inst.install(home=home)
    doc = inst._toml_loads(state.config_path(home).read_text())
    argv = parse_hook_command(doc["hooks"]["turn_end"][0])
    env = {k: v for k, v in os.environ.items() if not k.startswith("JCODE_HOOK")}
    env.update(_env("turn_end_anthropic.json"))
    env["JCODE_HOME"] = str(home)
    run = subprocess.run(argv, env=env, cwd=str(tmp_path), stdin=subprocess.DEVNULL,
                         capture_output=True, timeout=60)
    assert run.returncode == 0, run.stderr
    rows = state.ledger_rows(home)
    assert len(rows) == 1 and rows[0]["usage"]["cache_write_tokens"] == 1000


# --- session store --------------------------------------------------------

def test_read_session_dedupes_journal_and_keeps_coverage():
    s = sess.read_session(FIX / "sessions" / "session_fox_1764547200000_42.json")
    assert s["requests"] == 3  # msg_a2 is in both snapshot and journal
    assert (s["input_tokens"], s["output_tokens"]) == (900, 280)
    assert (s["cache_read_tokens"], s["cache_read_tokens_requests"]) == (23000, 2)
    assert (s["cache_write_tokens"], s["cache_write_tokens_requests"]) == (1000, 2)
    assert s["last_prompt_tokens"] == 12500
    assert s["journal_entries"] == 1 and s["model"] == "claude-sonnet-fixture"
    assert s["updated_ts"] > s["created_ts"]


def test_collect_window_and_session_without_usage(home):
    sdir = home / "sessions"
    sdir.mkdir()
    for p in (FIX / "sessions").iterdir():
        (sdir / p.name).write_bytes(p.read_bytes())
    now = sess._parse_time("2026-12-01T00:00:00Z")
    assert len(sess.collect(home, days=60, now=now)) == 2
    recent = sess.collect(home, days=7, now=now)
    assert [s["session_id"] for s in recent] == ["session_fox_1764547200000_42"]
    t = sess.totals(sess.collect(home, days=60, now=now))
    assert t["sessions"] == 2 and t["sessions_with_usage"] == 1 and t["requests"] == 3


def test_summary_cli_json_has_no_dollar_fields(home, capsys):
    assert sess.main(["summary", "--json"]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["session_store"]["sessions"] == 0
    assert "cost" not in out and "usd" not in out.lower() and "$" not in out


# --- installer ------------------------------------------------------------

EXISTING = """# my jcode config
model = "x"

[hooks]
# notify me
turn_end = "~/bin/notify"
session_start = [
  "~/bin/a",   # first
  "~/bin/b",
]
pre_tool = "~/bin/policy"

[provider]
name = "anthropic"
"""


def test_install_fresh_home(home):
    r = inst.install(home=home)
    doc = inst._toml_loads(state.config_path(home).read_text())
    for event in inst.EVENTS:
        (cmd,) = doc["hooks"][event]
        argv = parse_hook_command(cmd)
        assert argv[1:] == [str(state.plugin_dir(home) / "jcode_hook_bridge.py"), event]
        assert Path(argv[0]).is_absolute() and Path(argv[0]).is_file()
    assert all((state.plugin_dir(home) / m).is_file() for m in inst.PAYLOAD_MODULES)
    assert r["changed"] and r["backup"] is None
    assert inst.install(home=home)["changed"] is False


def test_install_preserves_foreign_hooks_and_round_trips(home):
    cfg = state.config_path(home)
    cfg.write_text(EXISTING)
    before = inst._toml_loads(EXISTING)
    r = inst.install(home=home)
    text = cfg.read_text()
    doc = inst._toml_loads(text)
    assert "# my jcode config" in text and "# notify me" in text
    assert doc["hooks"]["turn_end"][0] == "~/bin/notify"
    assert inst.is_ours(doc["hooks"]["turn_end"][1], inst.bridge_path(home), "turn_end")
    assert doc["hooks"]["session_start"][:2] == ["~/bin/a", "~/bin/b"]
    assert doc["hooks"]["pre_tool"] == "~/bin/policy" and doc["provider"] == before["provider"]
    assert Path(r["backup"]).read_text() == EXISTING
    inst.uninstall(home=home)
    after = inst._toml_loads(cfg.read_text())
    assert after["hooks"]["turn_end"] == ["~/bin/notify"]
    assert after["hooks"]["session_start"] == ["~/bin/a", "~/bin/b"]
    assert "session_end" not in after["hooks"]
    assert {k: v for k, v in after.items() if k != "hooks"} == {k: v for k, v in before.items() if k != "hooks"}
    assert not state.plugin_dir(home).exists()


@pytest.mark.parametrize("text", [
    'hooks = { turn_end = "x" }\n',
    'hooks.turn_end = "x"\n',
    '[hooks]\nturn_end = 5\n',
    '[hooks\nbroken',
])
def test_install_refuses_unsafe_configs_without_writing(home, text):
    cfg = state.config_path(home)
    cfg.write_text(text)
    with pytest.raises(RuntimeError):
        inst.install(home=home)
    assert cfg.read_text() == text
    # Review fix 1: a refused install leaves no orphaned payload behind.
    assert not state.plugin_dir(home).exists()


@pytest.mark.skipif(os.name != "posix", reason="symlink semantics")
def test_install_refuses_symlinked_config(home, tmp_path):
    target = tmp_path / "elsewhere.toml"
    target.write_text("")
    state.config_path(home).symlink_to(target)
    with pytest.raises(RuntimeError):
        inst.install(home=home)


def test_dry_run_writes_nothing(home):
    r = inst.install(home=home, dry_run=True)
    assert r["changed"] and not state.config_path(home).exists() and not state.plugin_dir(home).exists()


@pytest.mark.parametrize("path", [
    "/home/a b/.jcode/token-optimizer/plugin/jcode_hook_bridge.py",
    "C:\\Users\\x\\.jcode\\token-optimizer\\plugin\\jcode_hook_bridge.py",
    "/home/o'neil/.jcode/token-optimizer/plugin/jcode_hook_bridge.py",
])
def test_command_quoting_matches_jcode_parser(path):
    py = "C:\\Python 3\\python.exe" if path.startswith("C:") else "/usr/bin/python3"
    cmd = inst.hook_command(py, PurePosixPath(path) if not path.startswith("C:") else path, "turn_end")
    assert parse_hook_command(cmd) == [py, str(path), "turn_end"]
    assert inst.is_ours(cmd, path, "turn_end")
    assert not inst.is_ours(cmd, path, "session_end")
    assert not inst.is_ours(cmd, path.replace(".jcode", ".jcode-other"))
    assert not inst.is_ours("~/bin/notify jcode_hook_bridge.py", path)


# --- doctor ---------------------------------------------------------------

def test_doctor_before_and_after_install(home):
    names = {c["name"]: c["status"] for c in jcode_doctor.run_checks(home=home, env={})}
    assert names["hook turn_end"] == "fail"
    inst.install(home=home)
    bridge.handle("turn_end", _env("turn_end_anthropic.json"))
    checks = jcode_doctor.run_checks(home=home, env={"JCODE_HOOK_TURN_END": "x"})
    by = {c["name"]: c for c in checks}
    assert all(by[f"hook {e}"]["status"] == "pass" for e in inst.EVENTS)
    assert by["env JCODE_HOOK_TURN_END"]["status"] == "warn"
    assert by["turn_end ledger"]["status"] == "pass"
    assert not any(c["status"] == "fail" for c in checks)


# --- review fixes (a5bc385) ----------------------------------------------

@pytest.mark.skipif(os.name != "posix", reason="needs symlink creation")
def test_append_jsonl_refuses_symlink_without_o_nofollow(tmp_path, monkeypatch):
    """Windows has no O_NOFOLLOW; the ledger must still never write through a link."""
    target = tmp_path / "victim.txt"
    target.write_text("keep\n")
    link = tmp_path / "turns.jsonl"
    link.symlink_to(target)
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    assert state.append_jsonl(link, {"a": 1}) is False
    assert target.read_text() == "keep\n"


@pytest.mark.parametrize("ts", [True, False, float("nan"), float("inf"), float("-inf")])
def test_ledger_summary_rejects_bool_and_non_finite_ts(ts):
    row = state.turn_record(_env("turn_end_anthropic.json"))
    row["ts"] = ts
    assert state.summarize_ledger([row])["turns"] == 0


def test_summary_cli_honours_home(tmp_path, home, capsys):
    other = tmp_path / "other-jcode"
    (other / "sessions").mkdir(parents=True)
    for p in (FIX / "sessions").iterdir():
        (other / "sessions" / p.name).write_bytes(p.read_bytes())
    state.append_jsonl(state.data_dir(other) / state.LEDGER_NAME,
                       state.turn_record(_env("turn_end_anthropic.json")))
    assert sess.main(["summary", "--json", "--days", "100000", "--home", str(other)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["session_store"]["requests"] == 3
    assert data["turn_ledger"]["turns"] == 1
    assert sess.main(["summary", "--home", str(other)]) == 0
    assert str(other) in capsys.readouterr().out


def _fake_windows_python(dirpath, with_pythonw=True):
    dirpath.mkdir(parents=True, exist_ok=True)
    (dirpath / "python.exe").write_bytes(b"")
    if with_pythonw:
        (dirpath / "pythonw.exe").write_bytes(b"")
    return str(dirpath / "python.exe")


def test_windows_prefers_trusted_sibling_pythonw(tmp_path):
    py = _fake_windows_python(tmp_path / "Python313")
    trusted = lambda p: True  # noqa: E731
    got = inst._prefer_pythonw(py, windows=True, in_venv=False, trusted=trusted)
    assert Path(got).name == "pythonw.exe"
    # No console window needed: the observer's stdout is never read by jcode,
    # and the bridge prints nothing.
    assert "print(" not in (SCRIPTS / "jcode_hook_bridge.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("case", ["posix", "venv", "windowsapps", "untrusted", "missing"])
def test_pythonw_is_not_used_when_unsafe_or_unavailable(tmp_path, case):
    sub = "WindowsApps" if case == "windowsapps" else "Python313"
    py = _fake_windows_python(tmp_path / sub, with_pythonw=case != "missing")
    got = inst._prefer_pythonw(
        py, windows=case != "posix", in_venv=case == "venv",
        trusted=(lambda p: not p.endswith("pythonw.exe")) if case == "untrusted" else (lambda p: True))
    assert got == py


# --- Windows faults (pytest-windows, run 46668531282), faked on any OS -------

def _windows_3_12_set_blocking(monkeypatch):
    """Windows Python 3.12+: os has no O_NONBLOCK, and os.set_blocking exists
    but works on pipes only, so on a regular file it raises."""
    monkeypatch.delattr(os, "O_NONBLOCK", raising=False)

    def set_blocking(fd, blocking):
        raise OSError(22, "Invalid argument")  # SetNamedPipeHandleState on a file

    monkeypatch.setattr(os, "set_blocking", set_blocking, raising=False)


def test_events_read_back_where_set_blocking_rejects_files(home, monkeypatch):
    _windows_3_12_set_blocking(monkeypatch)
    assert bridge.handle("session_start", {"JCODE_HOOK_SESSION_ID": "s_abc", "JCODE_HOOK_SOURCE": "resume"})
    events = state.read_jsonl(state.data_dir(home) / state.EVENTS_NAME)
    assert [e["source"] for e in events] == ["resume"]
    assert [e["source"] for e in state.read_jsonl(state.data_dir(home) / state.EVENTS_NAME, home=home)] \
        == ["resume"]


def test_journal_is_read_where_set_blocking_rejects_files(monkeypatch):
    _windows_3_12_set_blocking(monkeypatch)
    s = sess.read_session(FIX / "sessions" / "session_fox_1764547200000_42.json")
    assert s["requests"] == 3 and s["journal_entries"] == 1


@pytest.mark.parametrize("with_home", [False, True])
def test_crlf_session_files_read_like_lf(home, with_home):
    sdir = home / "sessions"
    sdir.mkdir()
    for p in (FIX / "sessions").iterdir():
        raw = p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        (sdir / p.name).write_bytes(raw)
    assert b"\r\n" in (sdir / "session_fox_1764547200000_42.journal.jsonl").read_bytes()
    s = sess.read_session(sdir / "session_fox_1764547200000_42.json", home=home if with_home else None)
    assert s["requests"] == 3 and s["journal_entries"] == 1
    assert (s["input_tokens"], s["output_tokens"]) == (900, 280)


def test_append_jsonl_opens_binary_so_windows_writes_one_lf_row(home, monkeypatch):
    seen = []
    real_open = os.open
    monkeypatch.setattr(os, "O_BINARY", 0x40000000, raising=False)  # value only marks the flag

    def recording_open(path, flags, *a, **kw):
        seen.append(flags)
        return real_open(path, flags & ~0x40000000, *a, **kw)

    monkeypatch.setattr(os, "open", recording_open)
    for kw in ({}, {"home": home}):
        seen.clear()
        assert state.append_jsonl(state.data_dir(home) / "x.jsonl", {"a": 1}, **kw)
        assert seen and seen[-1] & 0x40000000


def test_no_home_jsonl_refuses_a_junction(tmp_path, monkeypatch):
    """A Windows junction or WSL link has a plain st_mode: is_symlink misses it."""
    from types import SimpleNamespace
    target = tmp_path / "turns.jsonl"
    target.write_text('{"a": 1}\n')
    real_lstat = os.lstat

    def lstat(p, *a, **kw):
        st = real_lstat(p, *a, **kw)
        if os.fspath(p) == str(target):
            return SimpleNamespace(st_mode=0o100644, st_reparse_tag=0xA000001D, st_file_attributes=0x420,
                                   st_size=st.st_size, st_mtime=st.st_mtime)
        return st

    monkeypatch.setattr(os, "lstat", lstat)
    assert state.read_jsonl(target) == []
    assert state.append_jsonl(target, {"b": 2}) is False
    assert target.read_text() == '{"a": 1}\n'


def _windows_removal(monkeypatch):
    """No dir_fd (Windows): removal takes the pinned path branch."""
    monkeypatch.setattr(state, "HAS_DIR_FD", False)
    monkeypatch.setattr(state, "HAS_PIN_REMOVAL", True, raising=False)


def test_windows_uninstall_round_trip_removes_the_plugin_folder(home, monkeypatch):
    _windows_removal(monkeypatch)
    test_install_preserves_foreign_hooks_and_round_trips(home)


def test_windows_uninstall_removes_only_our_files(home, monkeypatch):
    _windows_removal(monkeypatch)
    inst.install(home=home)
    plugin = state.plugin_dir(home)
    (plugin / "__pycache__").mkdir()
    (plugin / "__pycache__" / "jcode_state.cpython-312.pyc").write_bytes(b"x")
    (plugin / "__pycache__" / "mine.cpython-312.pyc").write_bytes(b"x")
    (plugin / "notes.txt").write_text("user's")
    r = inst.uninstall(home=home)["plugin_removal"]
    assert sorted(r["removed"]) == sorted(inst.PAYLOAD_MODULES)
    assert r["kept"] == ["__pycache__", "notes.txt"] and not r["left_in_place"]
    assert (plugin / "notes.txt").read_text() == "user's"
    assert sorted(p.name for p in plugin.rglob("*")) == ["__pycache__", "mine.cpython-312.pyc", "notes.txt"]
