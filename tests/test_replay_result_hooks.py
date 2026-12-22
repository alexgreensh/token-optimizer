"""The exact meter and the hook replay, on synthetic transcripts with hand-worked prices."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import oracle_exact_context as exact  # noqa: E402

NOISE = "/etc/profile: line 7: /opt/tool/with/a/long/path/env: No such file or directory\n"


def usage(read=0, wrote=0, fresh=0, out=0, short=0):
    return {"cache_read_input_tokens": read, "cache_creation_input_tokens": wrote,
            "input_tokens": fresh, "output_tokens": out,
            "cache_creation": {"ephemeral_5m_input_tokens": short}}


def call(mid, use, command="./run"):
    return {"type": "assistant", "requestId": mid, "message": {
        "id": mid, "model": "claude-opus-5-5", "usage": use, "content": [
            {"type": "tool_use", "id": "t" + mid, "name": "Bash", "input": {"command": command}}]}}


def result(mid, text):
    return {"type": "user", "toolUseResult": {"stdout": text, "stderr": "", "interrupted": False,
                                              "isImage": False},
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t" + mid, "content": text}]}}


def write(folder, name, rows):
    folder.mkdir(exist_ok=True)
    (folder / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(folder / name)


@pytest.fixture
def corpus(tmp_path):
    rows = [{"type": "user", "message": {"role": "user", "content": "go"}}]
    total = 0
    for n in range(4):
        rows.append(call("m%d" % n, usage(read=total, wrote=1000, out=10), "./run%d" % n))
        total += 1000
        rows.append(result("m%d" % n, NOISE + "value %d\n" % n))
    rows.append(call("last", usage(read=total, wrote=1000, out=10)))
    write(tmp_path / "c", "one.jsonl", rows)
    return tmp_path / "c"


def test_bill_is_the_hand_worked_sum_and_every_unit_is_assigned(corpus):
    comps, requests, bill, _, _ = exact.walk(exact.corpus_files(str(corpus))[0])
    prompt = 5 * 1000 * 2.0 + (0 + 1000 + 2000 + 3000 + 4000) * 0.1
    assert requests == 5
    assert bill == pytest.approx(prompt + 5 * 10 * 5.0)
    assert sum(c.cost for c in comps) == pytest.approx(prompt)


def test_five_minute_writes_and_fresh_input_have_their_own_price(tmp_path):
    path = write(tmp_path / "c", "s.jsonl", [
        {"type": "user", "message": {"role": "user", "content": "go"}},
        call("a", usage(wrote=1000, short=400, fresh=50))])
    assert exact.walk(path)[2] == pytest.approx(400 * 1.25 + 600 * 2.0 + 50)


def test_real_price_changes_reads_only(corpus):
    path = exact.corpus_files(str(corpus))[0]
    listed = exact.walk(path)[2]
    real = sum(row[2] for row in exact.real_costs(path))
    assert listed - real == pytest.approx(10000 * 0.05)
    assert exact.READ == 0.1


def test_report_prints_no_transcript_text(corpus):
    out = subprocess.run([sys.executable, str(REPO / "scripts/oracle_exact_context.py"),
                          str(corpus)], capture_output=True, text=True, check=True).stdout
    assert "res:Bash" in out and "real%" in out
    assert "/opt/tool" not in out and "value" not in out


def replay(corpus, *extra):
    out = subprocess.run([sys.executable, str(REPO / "scripts/replay_result_hooks.py"),
                          str(corpus), "--jobs", "1", *extra], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_replay_counts_repeats_and_the_kill_switch_removes_them(corpus):
    on = replay(corpus)
    assert "calls=4" in on and "carry_shell_noise_shrink" in on
    assert " 3 calls" in on  # the first copy is shown, three repeats are cut
    assert "gaining 1 losing 0" in on
    off = replay(corpus, "--env", "TOKEN_OPTIMIZER_SHELL_NOISE=0")
    assert "TOTAL 0.000% of bill" in off and "carry_shell_noise_shrink" not in off


def test_a_compaction_in_the_recording_shows_the_block_again(corpus):
    path = Path(exact.corpus_files(str(corpus))[0])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows.insert(5, {"type": "user", "isCompactSummary": True,
                    "message": {"role": "user", "content": "summary of the work so far"}})
    write(corpus, "one.jsonl", rows)
    assert " 2 calls" in replay(corpus)


def test_an_empty_corpus_is_an_error_not_a_zero(tmp_path):
    (tmp_path / "e").mkdir()
    for script in ("oracle_exact_context.py", "replay_result_hooks.py"):
        out = subprocess.run([sys.executable, str(REPO / "scripts" / script), str(tmp_path / "e")],
                             capture_output=True, text=True)
        assert out.returncode != 0
