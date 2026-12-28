#!/usr/bin/env python3
"""Regression tests for #361: delta mode must not trap the host in a read/edit loop.

When a file changes outside Edit/Write (shell, formatter, the user's editor),
Claude Code refuses the next Edit until a Read of that file actually succeeds.
A denied Read never counts. Delta mode answers the first re-read with a diff
(a deny), which is fine as information, but the follow-up Read must go through
to the host as a real read instead of being answered with another deny.

Run: python3 -m pytest tests/test_delta_reread_after_external_change.py -v
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from test_delta_negative_savings_guard import (
    _get_cached_content,
    _get_file_entry,
    _run_read_cache,
    _seed_cache_entry,
)

SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _gated_host() -> bool:
    return os.environ.get("TOKEN_OPTIMIZER_RUNTIME", "claude") == "claude"


def _read(tmp_path: Path, path: Path, n: int, extra_env: dict | None = None, **tool_input) -> dict:
    payload = {
        "hookEventName": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(path), **tool_input},
        "tool_use_id": f"toolu_{n}",
        "session_id": SESSION,
        "agent_id": SESSION,
    }
    out = _run_read_cache(tmp_path, ["--quiet"], payload, extra_env=extra_env)
    assert out.returncode == 0, out.stderr
    from read_delivery_fixture import finish_allowed
    finish_allowed(out, payload, {**os.environ, "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path), **(extra_env or {})})
    if not out.stdout.strip():
        return {}
    return json.loads(out.stdout.strip()).get("hookSpecificOutput", {})


def _bump(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    time.sleep(0.01)
    now = time.time_ns()
    os.utime(str(path), ns=(now, now))


def _make(tmp_path: Path) -> tuple[Path, list[str]]:
    lines = []
    for i in range(60):
        lines += [f"def func_{i}(a, b):\n", f"    value_{i} = a + b + {i}\n", f"    return value_{i}\n", "\n"]
    f = tmp_path / "mod.py"
    f.write_text("".join(lines), encoding="utf-8")
    return f, lines


def test_reread_after_delta_is_allowed(tmp_path):
    f, lines = _make(tmp_path)
    assert _read(tmp_path, f, 1).get("permissionDecision") != "deny"

    lines[101] = "    value_25 = 'changed by sed'\n"
    _bump(f, "".join(lines))

    delta = _read(tmp_path, f, 2)
    assert delta.get("permissionDecision") == "deny"
    assert "changed by sed" in delta.get("additionalContext", "")

    # The host refused the Edit and the agent reads again: this must reach the host.
    again = _read(tmp_path, f, 3)
    assert (again.get("permissionDecision") != "deny") == _gated_host(), again
    # Every later unchanged re-read may be substituted again.
    third = _read(tmp_path, f, 4)
    assert "unchanged" in json.dumps(third) or third.get("permissionDecision") == "deny"


def test_ranged_reread_after_delta_is_allowed(tmp_path):
    f, lines = _make(tmp_path)
    _read(tmp_path, f, 1)
    lines[5] = "    value_1 = 'x'\n"
    _bump(f, "".join(lines))
    assert _read(tmp_path, f, 2).get("permissionDecision") == "deny"
    again = _read(tmp_path, f, 3, offset=1, limit=20)
    assert again.get("permissionDecision") != "deny", again


def test_second_external_change_gets_a_fresh_delta(tmp_path):
    f, lines = _make(tmp_path)
    _read(tmp_path, f, 1)
    lines[1] = "    value_0 = 'a'\n"
    _bump(f, "".join(lines))
    assert _read(tmp_path, f, 2).get("permissionDecision") == "deny"
    assert (_read(tmp_path, f, 3).get("permissionDecision") != "deny") == _gated_host()
    lines[2] = "    return 'b'\n"
    _bump(f, "".join(lines))
    again = _read(tmp_path, f, 4)
    assert again.get("permissionDecision") == "deny"
    assert "return 'b'" in again.get("additionalContext", "")


def test_duplicate_hook_call_for_same_tool_use_does_not_consume_marker(tmp_path):
    f, lines = _make(tmp_path)
    _read(tmp_path, f, 1)
    lines[9] = "    value_2 = 'z'\n"
    _bump(f, "".join(lines))
    assert _read(tmp_path, f, 2).get("permissionDecision") == "deny"
    first = _read(tmp_path, f, 3)
    assert (first.get("permissionDecision") != "deny") == _gated_host()
    # A repeated hook invocation of the same tool use keeps the same host behavior.
    assert _read(tmp_path, f, 3).get("permissionDecision") != "deny"


def test_edit_after_delta_clears_marker(tmp_path):
    f, lines = _make(tmp_path)
    _read(tmp_path, f, 1)
    lines[9] = "    value_2 = 'q'\n"
    _bump(f, "".join(lines))
    assert _read(tmp_path, f, 2).get("permissionDecision") == "deny"
    lines[9] = "    value_2 = 'edited'\n"
    _bump(f, "".join(lines))
    inv = {
        "hookEventName": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(f)},
        "session_id": SESSION,
        "agent_id": SESSION,
    }
    assert _run_read_cache(tmp_path, ["--invalidate", "--quiet"], inv).returncode == 0
    entry = _get_file_entry(tmp_path, SESSION, str(f))
    assert entry["last_replacement_type"] != "delta_served"
    assert int(entry.get("delta_debit_tokens", 0) or 0) == 0


def test_post_delta_reread_is_logged_with_its_own_reason(tmp_path):
    f, lines = _make(tmp_path)
    _read(tmp_path, f, 1)
    lines[3] = "\n"
    _bump(f, "".join(lines) + "# extra\n")
    assert _read(tmp_path, f, 2).get("permissionDecision") == "deny"
    assert (_read(tmp_path, f, 3).get("permissionDecision") != "deny") == _gated_host()
    logs = list(tmp_path.rglob("*.jsonl"))
    text = "\n".join(p.read_text(errors="replace") for p in logs)
    assert not _gated_host() or "post_delta_reread" in text



def test_post_delta_full_reread_reverses_only_the_prior_delta_credit(tmp_path):
    target, lines = _make(tmp_path)
    env = {"TOKEN_OPTIMIZER_RUNTIME": "claude"}
    assert _read(tmp_path, target, 1, extra_env=env).get("permissionDecision") != "deny"
    lines[101] = "    value_25 = 'changed for delta netting'\n"
    _bump(target, "".join(lines))

    delta = _read(tmp_path, target, 2, extra_env=env)
    assert delta.get("permissionDecision") == "deny"
    before_cached = _get_cached_content(tmp_path, SESSION, str(target))

    again = _read(tmp_path, target, 3, extra_env=env)
    assert again.get("permissionDecision") != "deny", again

    entry = _get_file_entry(tmp_path, SESSION, str(target))
    after_cached = _get_cached_content(tmp_path, SESSION, str(target))
    assert list(entry["ranges_seen"]).count([0, 0]) == 1
    assert after_cached["cached_at"] == before_cached["cached_at"]

    conn = sqlite3.connect(str(tmp_path / "trends.db"))
    rows = conn.execute(
        "SELECT event_type, tokens_saved FROM savings_events "
        "WHERE event_type IN ('delta_read', 'delta_read_reread') ORDER BY id"
    ).fetchall()
    compression = conn.execute(
        "SELECT feature, original_tokens, compressed_tokens FROM compression_events "
        "WHERE feature IN ('delta_read', 'delta_read_reread') ORDER BY id"
    ).fetchall()
    conn.close()

    by_type = {}
    for event_type, tokens in rows:
        by_type[event_type] = by_type.get(event_type, 0) + int(tokens)
    credit = by_type["delta_read"]
    debit = by_type["delta_read_reread"]

    # Fixture arithmetic: if the edited file is O tokens and the displayed diff
    # is D tokens, read #2 booked +(O-D). The forced full read consumes O, so the
    # debit is exactly the earlier credit +(O-D), not O again:
    # (O-D) - (O-D) = 0. The true cycle still costs the D-token diff, hence <= 0.
    assert credit > 0
    assert debit == credit
    assert credit - debit <= 0

    comp_by_feature = {feature: (int(orig), int(comp)) for feature, orig, comp in compression}
    delta_orig, delta_comp = comp_by_feature["delta_read"]
    debit_orig, debit_comp = comp_by_feature["delta_read_reread"]
    assert delta_orig - delta_comp == credit
    assert (debit_orig, debit_comp) == (0, credit)
    assert (delta_orig - delta_comp) + (debit_orig - debit_comp) <= 0


def test_post_delta_reread_is_not_forced_on_hermes(tmp_path):
    target, lines = _make(tmp_path)
    env = {"TOKEN_OPTIMIZER_RUNTIME": "hermes"}
    assert _read(tmp_path, target, 1, extra_env=env).get("permissionDecision") != "deny"
    lines[101] = "    value_25 = 'changed on hermes'\n"
    _bump(target, "".join(lines))

    delta = _read(tmp_path, target, 2, extra_env=env)
    assert delta.get("permissionDecision") == "deny"
    assert "No extra full read is needed just to satisfy the host" in delta["permissionDecisionReason"]
    assert "read the file once more" not in delta["permissionDecisionReason"]

    again = _read(tmp_path, target, 3, extra_env=env)
    assert again.get("permissionDecision") == "deny", again

    conn = sqlite3.connect(str(tmp_path / "trends.db"))
    debit_count = conn.execute(
        "SELECT COUNT(*) FROM savings_events WHERE event_type='delta_read_reread'"
    ).fetchone()[0]
    conn.close()
    assert debit_count == 0
