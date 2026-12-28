"""W2: classify a Bash command after it ran (post_run_classify) + its gate.

Synthetic inputs only. The full pre-registered gate run lives in
tests/fixtures/post_run_classify/gate_harness.py; these tests pin the
classifier table, the three modes, and verify the verifier: a classifier that
strips `rm -rf x &&` and a compressor that drops an error line must each turn
the gate red on items the real code passes.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
GATE_DIR = REPO / "tests" / "fixtures" / "post_run_classify"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(GATE_DIR))

import post_run_classify as prc  # noqa: E402
import gate_harness  # noqa: E402
import make_fixture  # noqa: E402


@pytest.mark.parametrize("command,expected", [
    ("cd /p && git diff", "git diff"),
    ("cd /p; git status", "git status"),
    ("export X=1; pytest -q", "pytest -q"),
    ("X=1 git diff", "git diff"),
    ("cd /p\ngit diff HEAD~1", "git diff HEAD~1"),
    ("git -C /p status", "git status"),
    ('git -C "/a b" -C /c diff --stat', "git diff --stat"),
    ('cd "/a b" && X=1 du -sh .', "du -sh ."),
    ("set -euo pipefail; cd /p; ls -la", "ls -la"),
    ("cd /p && grep -rn foo . | head -50", "grep -rn foo . | head -50"),
    ("cd /p && git diff > o.txt", "git diff > o.txt"),  # redirection kept verbatim
])
def test_classify_returns_effective_command(command, expected):
    assert prc.classify(command) == expected


@pytest.mark.parametrize("command", [
    "rm -rf x && git status",
    "git diff; git status",
    "for f in *; do cat $f; done",
    "cd /p && cat <<EOF\nx\nEOF",
    "cd /p && ls $(pwd)",
    "cd /p && wc -l `ls`",
    "cd /p && git diff || true",
    "cd /p && (git status)",
    "cd /p & git status",
    "cd - && git status",
    "set; git status",
    "",
])
def test_classify_gives_up_on_compound_or_unsafe(command):
    assert prc.classify(command) is None


@pytest.mark.parametrize("command", [
    "cd /p && git diff > o.txt",        # writes a file: not read-only
    "cd /p && git show HEAD:src/a.py",  # file content print
    "cd /p && sed -n 1,50p f",          # generic fallback, not allowed
    "cd /p && cat f.py",
    "cd /p && make",
    "cd /p && sqlite3 app.db \"delete from t\"",
    "git status",                       # already bare: the normal path owns it
])
def test_eligible_effective_refuses(command):
    assert prc.eligible_effective(command) is None


def test_eligible_effective_allows_pattern_specific():
    assert prc.eligible_effective("cd /p && git diff") == "git diff"
    assert prc.eligible_effective("git -C /p status") == "git status"


@pytest.mark.parametrize("raw,expected", [
    ("", "on"), ("shadow", "shadow"), ("1", "on"), ("on", "on"),
    ("0", "off"), ("off", "off"), ("bogus", "on"),
])
def test_mode_env(monkeypatch, raw, expected):
    monkeypatch.setenv(prc.ENV_VAR, raw)
    assert prc.mode() == expected


def _item(iid):
    return next(i for i in make_fixture.build(2)["items"] if i["id"] == iid)


def test_fixture_hash_is_pinned():
    assert gate_harness.canon_hash(make_fixture.build(1)) == gate_harness.PINNED_HASHES[1]
    assert gate_harness.canon_hash(make_fixture.build(2)) == gate_harness.PINNED_HASHES[2]


def test_shadow_changes_nothing_and_logs_opportunity(tmp_path):
    it = _item("P02-cd_semi")  # git status, review diffs always pass through
    shadow = gate_harness.run_hook(SCRIPTS, tmp_path, "sh", it["command"], it["stdout"], mode="shadow")
    off = gate_harness.run_hook(SCRIPTS, tmp_path, "off", it["command"], it["stdout"], mode="0")
    assert shadow["rc"] == 0 and off["rc"] == 0
    assert shadow["emitted"] is None and off["emitted"] is None
    assert gate_harness.opportunity_rows(shadow["snap"]) == (1, 0)
    assert gate_harness.opportunity_rows(off["snap"]) == (0, 0)


def test_on_mode_matches_bare_command(tmp_path):
    it, bare = _item("P02-cd_semi"), _item("P02-bare")
    on = gate_harness.run_hook(SCRIPTS, tmp_path, "on", it["command"], it["stdout"], mode="1")
    ref = gate_harness.run_hook(SCRIPTS, tmp_path, "bare", bare["command"], bare["stdout"], mode="1")
    assert on["emitted"] is not None
    assert gate_harness.norm(on["emitted"]) == gate_harness.norm(ref["emitted"])
    assert len(on["emitted"]) < len(it["stdout"])


@pytest.mark.parametrize("mode", ["0", "off"])
def test_kill_switch_leaves_newly_eligible_output_raw(tmp_path, mode):
    it = _item("P02-cd_semi")
    off = gate_harness.run_hook(SCRIPTS, tmp_path, "off", it["command"], it["stdout"], mode=mode)
    assert off["rc"] == 0 and off["emitted"] is None
    assert gate_harness.opportunity_rows(off["snap"]) == (0, 0)


@pytest.mark.parametrize("mode", [None, "1"])
def test_on_compression_is_measured_without_shadow_rows_and_expand_nets(tmp_path, mode):
    it = _item("P02-cd_semi")
    sid = "11111111-2222-3333-4444-555555555555"
    result = gate_harness.run_hook(SCRIPTS, tmp_path, "active", it["command"], it["stdout"],
                                   session=sid, mode=mode)
    assert result["rc"] == 0 and result["emitted"] is not None
    key = gate_harness.KEY_RE.findall(result["emitted"])[-1]
    assert gate_harness.archive_text(result["snap"], key) == it["stdout"]
    with sqlite3.connect(str(Path(result["snap"]) / "trends.db")) as conn:
        rows = conn.execute("SELECT feature, tier, verified, command_pattern, original_tokens - compressed_tokens "
                            "FROM compression_events").fetchall()
    assert len(rows) == 1
    assert rows[0][:4] == ("bash_compress_pipeline", "measured", 1, it["command"])
    credit = rows[0][4]
    assert credit > 0
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "active"),
           "TOKEN_OPTIMIZER_SNAPSHOT_DIR": result["snap"], "CLAUDE_SESSION_ID": sid,
           "TOKEN_OPTIMIZER_RUNTIME": "claude", "PYTHONPATH": str(SCRIPTS),
           "CLAUDE_PLUGIN_DATA": str(tmp_path / "active" / "plugin-data"),
           "TOKEN_OPTIMIZER_PLUGIN_DATA": str(tmp_path / "active" / "plugin-data")}
    code = ("import json, measure; "
            "print(json.dumps(measure._get_merged_savings(days=30)))")

    def summary():
        p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)

    assert summary()["total_tokens"] == credit
    for attempt in range(2):
        expanded = subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "expand", key],
                                  env=env, capture_output=True, text=True)
        assert expanded.returncode == 0, expanded.stderr
        assert it["stdout"] in expanded.stdout
        if attempt == 0:
            first = summary()
    with sqlite3.connect(str(Path(result["snap"]) / "trends.db")) as conn:
        debits = conn.execute("SELECT tokens_saved, detail FROM savings_events "
                             "WHERE event_type='tool_archive_reexpand'").fetchall()
        repeats = conn.execute("SELECT tokens_saved, detail FROM savings_events "
                               "WHERE event_type='expand_round_trip' AND tokens_saved > 0").fetchall()
    assert len(debits) == 1 and debits[0][0] > 0
    assert debits[0][1] == key + " (Bash)"
    assert first["total_tokens"] == credit - debits[0][0]
    # Only the first read reverses credit. Returning the same bytes again
    # costs another full delivery even when the next request is unknown.
    assert repeats == [(debits[0][0], key + " (bash_compress_pipeline) repeat")]
    net = summary()
    assert net["by_category"]["bash_archive_reexpand"]["tokens_saved"] == -debits[0][0]
    assert net["expand_round_trip_tokens"] == repeats[0][0]
    assert net["total_tokens"] == credit - debits[0][0] - repeats[0][0] < 0


_VERIFY_IDS = "D-00,E-02-bare,E-02-cd,P00-bare,P00-cd_semi"


def _gate(tmp_path, bad):
    return gate_harness.main(["--hook-dir", str(SCRIPTS), "--workdir", str(tmp_path / f"g-{bad or 'good'}"),
                              "--ids", _VERIFY_IDS, "--json-out", str(tmp_path / f"{bad or 'good'}.json"),
                              "--jobs", "4"] + (["--bad", bad] if bad else []))


def _fails(tmp_path, bad):
    import json
    rep = json.loads((tmp_path / f"{bad or 'good'}.json").read_text())["report"]
    return {r["id"]: r["fails"] for r in rep}


def test_gate_green_on_real_code(tmp_path):
    assert _gate(tmp_path, "") == 0
    assert not any(v for k, v in _fails(tmp_path, "").items() if k != gate_harness.NC_ID)


def test_verifier_bad_classifier_turns_gate_red(tmp_path):
    assert _gate(tmp_path, "classifier") == 1
    assert "7-negative-space" in _fails(tmp_path, "classifier")["D-00"]  # rm -rf build && git status


def test_verifier_bad_compressor_turns_gate_red(tmp_path):
    assert _gate(tmp_path, "compressor") == 1
    fails = _fails(tmp_path, "compressor")
    assert "4-preserved" in fails["E-02-bare"] and "4-preserved" in fails["E-02-cd"]
