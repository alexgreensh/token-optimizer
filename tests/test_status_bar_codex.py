"""`measure.py status-bar` on an invented Codex session.

The desktop band is a Claude app mod, so nobody sees a band on Codex, but the
command answers there too: it must find the rollout by a pasted id prefix and
must not report zero compactions for a rollout that records one.

Run: python3 -m pytest tests/test_status_bar_codex.py -q
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

MEASURE = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts" / "measure.py"
SID_A = "aaaaaaaa-1111-4222-8333-444444444444"
SID_B = "aaaabbbb-1111-4222-8333-444444444444"
MODEL = [("turn_context", {"model": "gpt-5.2-codex"})]
PAIRED = [("compacted", {"message": "s"}), ("event_msg", {"type": "context_compacted"})]
ALONE = [("event_msg", {"type": "context_compacted"})]
QUOTED = [("response_item", {"type": "message", "role": "assistant", "content": [
    {"type": "output_text", "text": '{"type":"compacted"} context_compacted'}]})]


def _rollout(home, sid, rows=(), folder="sessions/2026/10/03"):
    path = home / ".codex" / folder / f"rollout-2026-10-03T10-00-00-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [("session_meta", {"id": sid, "cwd": "/w"}), *rows]
    path.write_text("".join(json.dumps({"timestamp": f"2026-10-03T10:{i:02d}:00.000Z",
                                        "type": kind, "payload": payload}) + "\n"
                            for i, (kind, payload) in enumerate(rows)), encoding="utf-8")
    return path


def _run(home, session):
    drop = ("CLAUDE", "CODEX", "TOKEN_OPTIMIZER")
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    env.update({"HOME": str(home), "USERPROFILE": str(home),
                "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CODEX_HOME": str(home / ".codex"),
                "TOKEN_OPTIMIZER_PLUGIN_DATA": str(home / "data"),
                "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "snap"),
                "TOKEN_OPTIMIZER_RUNTIME": "codex"})
    proc = subprocess.run([sys.executable, str(MEASURE), "status-bar", "--session", session, "--json"],
                          capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture()
def home(tmp_path):
    home = tmp_path / "home"
    (home / ".codex" / "token-optimizer" / "checkpoints").mkdir(parents=True)
    return home


def test_full_id_finds_the_saves_and_claims_no_cache_lifetime(home):
    _rollout(home, SID_A, MODEL)
    cp = home / ".codex" / "token-optimizer" / "checkpoints" / f"{SID_A}-20261003-124125-stop.md"
    cp.write_text("# stop", encoding="utf-8")
    os.utime(cp, (5000, 5000))
    out = _run(home, SID_A)
    assert out["session_id"] == SID_A
    assert out["last_checkpoint_epoch"] == 5000
    # Codex rollouts record no cache-write lifetime: unknown, never a guess.
    assert out["cache_lifetime"] is None


@pytest.mark.parametrize("prefix", ["aaaaaaaa", "aaaa"])
def test_unique_prefix_resolves_to_the_session(home, prefix):
    _rollout(home, SID_A, MODEL)
    cp = home / ".codex" / "token-optimizer" / "checkpoints" / f"{SID_A}-20261003-124125-stop.md"
    cp.write_text("# stop", encoding="utf-8")
    cache = home / ".codex" / "token-optimizer" / f"quality-cache-{SID_A}.json"
    cache.write_text(json.dumps({"last_checkpoint_epoch": 2_000_000_000,
                                 "last_checkpoint_path": str(cp)}), encoding="utf-8")
    out = _run(home, prefix)
    assert out["session_id"] == SID_A
    # Read from the cache filed under the full id, which the prefix alone misses.
    assert out["last_checkpoint_epoch"] == 2_000_000_000


def test_prefix_shared_by_two_sessions_says_so(home):
    _rollout(home, SID_A, MODEL)
    _rollout(home, SID_B, MODEL)
    out = _run(home, "aaaa")
    assert "ambiguous" in out["savings_reason"] and "2" in out["savings_reason"]


def test_one_session_also_in_the_archive_is_not_ambiguous(home):
    _rollout(home, SID_A, MODEL)
    _rollout(home, SID_A, MODEL, folder="archived_sessions")
    assert _run(home, "aaaa")["session_id"] == SID_A


def test_prefix_is_matched_at_the_start_of_the_id_only(home):
    _rollout(home, SID_A, MODEL)
    for text in ("4444", "2026"):  # the id's tail, the file name's date
        assert _run(home, text)["session_id"] == "unknown"


# A compaction writes a `compacted` record and, right after, its paired
# context_compacted event: that pair is one. Older Codex wrote the event alone.
@pytest.mark.parametrize("rows,count", [
    (MODEL, 0),
    (MODEL + PAIRED, 1),                  # 1 pair
    (MODEL + ALONE, 1),                   # 1 event alone
    (PAIRED + MODEL + PAIRED, 2),         # 1 + 1
    (PAIRED + MODEL + ALONE, 2),          # 1 pair + 1 event alone
    (MODEL + QUOTED, 0),                  # text that quotes the markers
])
def test_compactions_are_codex_compactions(home, rows, count):
    _rollout(home, SID_A, rows)
    assert _run(home, SID_A)["compactions"] == count
