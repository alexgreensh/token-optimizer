"""Tests for scripts/replay_vfs.py and faithful VFS integration in scripts/bench_replay.py.

Verifies:
- Explicit state machine (ABSENT, KNOWN_FULL, UNKNOWN) with non-vacuous reachability.
- Zero real host filesystem reads (known-bad control with real file on disk).
- Known-bad controls: Read 1-> gutter stripping, Read -> Edit -> Read post-edit VFS,
  Read -> Bash cat, compaction boundary reset, partial Read fail-closed,
  failed/ambiguous Edit fail-closed, private-path sanitization.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from scripts import bench_replay as replay
from scripts import replay_vfs as vfs_mod


def _valid_python_lines(n: int = 183, changed: dict[int, str] | None = None) -> list[str]:
    changed = changed or {}
    lines = [
        '"""Synthetic Python module for replay VFS tests."""',
        "from __future__ import annotations",
        "import json",
        "import math",
        "",
    ]
    for i in range(6, n + 1):
        if i in changed:
            lines.append(changed[i])
        elif i % 10 == 0:
            lines.append(f"def handler_{i:03d}(ctx, payload, retry_limit=3):")
        elif i % 10 == 1:
            lines.append(f"    val = ctx.compute_score(payload, step={i})")
        elif i % 10 == 2:
            lines.append(f"    return {{'step': {i}, 'val': val, 'limit': retry_limit}}")
        else:
            lines.append(f"# comment line {i:03d} describing stage {i:03d} transition")
    return lines


def _with_gutter(lines: list[str], start: int = 1) -> str:
    return "\n".join(f"{start + idx:6d}\u2192{ln}" for idx, ln in enumerate(lines)) + "\n"


def _write_transcript(folder: Path, items: list[dict], cwd: str = "/virtual/repo") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "session.jsonl"
    with log.open("w", encoding="utf-8") as fh:
        idx = 0
        for item in items:
            if item.get("compact"):
                fh.write(json.dumps({
                    "type": "system",
                    "subtype": "compact_boundary",
                    "uuid": item.get("uuid", f"cb_{idx}"),
                }) + "\n")
                continue
            idx += 1
            cid = f"call_{idx}"
            fh.write(json.dumps({
                "type": "assistant",
                "cwd": item.get("cwd", cwd),
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": cid, "name": item["name"], "input": item["input"]}
                ]},
            }) + "\n")
            fh.write(json.dumps({
                "type": "user",
                "cwd": item.get("cwd", cwd),
                "message": {"role": "user", "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": cid,
                        "content": item["output"],
                        **({"is_error": True} if item.get("error") else {}),
                    }
                ]},
            }) + "\n")
    return log


def test_vfs_explicit_state_machine_all_states_and_monotonic_mtime(tmp_path):
    """Non-vacuously reach ABSENT, KNOWN_FULL, UNKNOWN and verify monotonic generation/mtime."""
    vfs = vfs_mod.ReplayVFS(tmp_path / "vfs")
    p = "/virtual/repo/src/app.py"

    # 1. ABSENT
    assert vfs.state_of(p) == vfs_mod.STATE_ABSENT
    _, mapped = vfs.map_vpath(p)
    assert not mapped.exists()

    # 2. ABSENT -> KNOWN_FULL (full Read with 1-> gutter)
    raw_lines = _valid_python_lines(43)
    raw_body = "\n".join(raw_lines) + "\n"
    vfs.prepare_read({"file_path": p}, _with_gutter(raw_lines), False, "/virtual/repo")
    rec1 = vfs.record_of(p)
    assert rec1 is not None and rec1.state == vfs_mod.STATE_KNOWN_FULL
    assert rec1.generation == 1
    assert mapped.read_text(encoding="utf-8") == raw_body
    st1 = mapped.stat()

    # 3. KNOWN_FULL -> KNOWN_FULL (idempotent identical Read preserves inode and mtime_ns)
    vfs.prepare_read({"file_path": p}, _with_gutter(raw_lines), False, "/virtual/repo")
    rec_same = vfs.record_of(p)
    assert rec_same is not None and rec_same.generation == 1 and rec_same.mtime_ns == rec1.mtime_ns
    st_same = mapped.stat()
    assert st_same.st_ino == st1.st_ino and st_same.st_mtime_ns == st1.st_mtime_ns

    # 4. KNOWN_FULL -> KNOWN_FULL via unambiguous Edit (advances generation and mtime_ns)
    vfs.apply_edit_call({
        "file_path": p,
        "old_string": "def handler_010(ctx, payload, retry_limit=3):",
        "new_string": "def handler_010(ctx, payload, retry_limit=9):",
    }, "/virtual/repo")
    rec2 = vfs.record_of(p)
    assert rec2 is not None and rec2.state == vfs_mod.STATE_KNOWN_FULL
    assert rec2.generation == 2 and rec2.mtime_ns > rec1.mtime_ns
    assert "retry_limit=9" in mapped.read_text(encoding="utf-8")

    # 5. KNOWN_FULL -> UNKNOWN via ambiguous/unmatched Edit (unlinks physical file, fails closed)
    vfs.apply_edit_call({
        "file_path": p,
        "old_string": "NON_EXISTENT_STRING_XYZ",
        "new_string": "replacement",
    }, "/virtual/repo")
    rec3 = vfs.record_of(p)
    assert rec3 is not None and rec3.state == vfs_mod.STATE_UNKNOWN
    assert rec3.generation == 3
    assert not mapped.exists()

    # 6. UNKNOWN -> KNOWN_FULL via Write
    vfs.apply_write({"file_path": p, "content": "print('recreated')\n"}, "/virtual/repo")
    rec4 = vfs.record_of(p)
    assert rec4 is not None and rec4.state == vfs_mod.STATE_KNOWN_FULL
    assert rec4.generation == 4 and rec4.mtime_ns > rec2.mtime_ns
    assert mapped.read_text(encoding="utf-8") == "print('recreated')\n"


def test_vfs_never_reads_real_host_file_and_fails_closed_when_unknown(tmp_path):
    """Known-bad control: even if a real file exists on the host at the recorded path,
    ReplayVFS never reads it and leaves unknown/partial paths absent in sandbox."""
    real_host_file = tmp_path / "real_secret_host.py"
    real_host_file.write_text("REAL_HOST_SECRET = 'do_not_touch'\n", encoding="utf-8")

    vfs = vfs_mod.ReplayVFS(tmp_path / "vfs")
    # Ranged Read on unknown file -> UNKNOWN, physical file absent (never copied from host!)
    mapped = vfs.prepare_read(
        {"file_path": str(real_host_file), "offset": 10, "limit": 20},
        "    10\u2192some slice\n",
        False,
        str(tmp_path),
    )
    assert mapped is not None
    assert vfs.state_of(str(real_host_file), str(tmp_path)) == vfs_mod.STATE_UNKNOWN
    assert not mapped.exists()

    if os.name == "nt":
        return  # Recorded commands carry POSIX paths; drive paths are not rewritten.
    # Bash `cat` targeting real host path gets rewritten inside vfs_root (which does not exist).
    rewritten = vfs.rewrite_bash_command(f"cat {real_host_file}", str(tmp_path))
    assert rewritten == f"cat {mapped}"
    assert mapped.is_relative_to(vfs.root) and not mapped.exists()


def test_vfs_sanitizes_private_path_components_and_blocks_traversal(tmp_path):
    """Private guard tokens (.codex, .claude, projects, token-optimizer) and '..' never leak."""
    vfs = vfs_mod.ReplayVFS(tmp_path / "vfs")
    for raw in (
        "/Users/example/.claude/projects/secret.py",
        "/Users/example/.codex/sessions/foo.py",
        "/Users/example/.claude/token-optimizer/state.json",
        "/virtual/repo/../../etc/passwd",
    ):
        _, mapped = vfs.map_vpath(raw)
        assert mapped.is_relative_to(vfs.root)
        low = str(mapped).replace("\\", "/").casefold() + "/"
        for forbidden in ("/.codex/", "/.claude/projects/", "/.claude/token-optimizer/"):
            assert forbidden not in low


def test_known_bad_read_gutter_blocks_structure_map_until_vfs_strips_it(tmp_path):
    """Known-bad control: raw 1-> gutter in VFS breaks structure_map ast.parse;
    ReplayVFS gutter stripping lets Read -> Read fire structure_map in replay."""
    import structure_map

    py_lines = _valid_python_lines(183)
    guttered = _with_gutter(py_lines)

    # Known-bad control: passing raw guttered text directly fails ast_parse!
    bad = structure_map.summarize_code_file("/virtual/repo/src/engine.py", content=guttered)
    assert not bad.eligible and bad.reason == "ast_parse_failed"

    # Fixed path: ReplayVFS strips gutter cleanly -> Read -> Read fires structure_map!
    log = _write_transcript(tmp_path / "logs", [
        {"name": "Read", "input": {"file_path": "/virtual/repo/src/engine.py"}, "output": guttered},
        {"name": "Read", "input": {"file_path": "/virtual/repo/src/engine.py"}, "output": guttered},
    ])
    rt, evs = replay.read_run(log)
    home = tmp_path / "home"
    home.mkdir()
    stats, delivered = replay.run_tree(replay.Hooks(REPO, home, rt), evs, 1)
    row = stats.report()
    assert row["failed"] == 0 and row["other_denials"] == 0
    assert row["identical_denials"] == 1
    assert row["net_saved"] > 2500
    assert "already in context" in " ".join(delivered[2])


def test_known_bad_read_edit_read_no_spurious_other_denial_and_read_cat_fires(tmp_path):
    """Effect verifier: Read -> Edit -> Read has other_denials=0 (was 1 before VFS Edit),
    and Read -> Bash cat fires bash_reread_unchanged with transcript_path + shared VFS."""
    py1 = _valid_python_lines(183)
    py2 = _valid_python_lines(183, changed={
        90: "def handler_090(ctx, payload, retry_limit=7):",
        91: "    val = ctx.compute_score_v2(payload, step=90)",
    })
    log = _write_transcript(tmp_path / "logs", [
        {"name": "Read", "input": {"file_path": "/virtual/repo/src/engine.py"}, "output": _with_gutter(py1)},
        {"name": "Bash", "input": {"command": "cat /virtual/repo/src/engine.py"}, "output": "\n".join(py1) + "\n"},
        {"name": "Edit", "input": {
            "file_path": "/virtual/repo/src/engine.py",
            "old_string": "def handler_090(ctx, payload, retry_limit=3):\n    val = ctx.compute_score(payload, step=90)",
            "new_string": "def handler_090(ctx, payload, retry_limit=7):\n    val = ctx.compute_score_v2(payload, step=90)",
        }, "output": "Updated /virtual/repo/src/engine.py"},
        {"name": "Read", "input": {"file_path": "/virtual/repo/src/engine.py"}, "output": _with_gutter(py2)},
    ])
    rt, evs = replay.read_run(log)
    home = tmp_path / "home"
    home.mkdir()
    stats, delivered = replay.run_tree(replay.Hooks(REPO, home, rt), evs, 1)
    row = stats.report()
    assert row["failed"] == 0
    assert row["other_denials"] == 0
    assert "unchanged since your earlier full read" in delivered[2][0]
    assert delivered[4] == (_with_gutter(py2),)


def test_replay_compaction_boundary_resets_carry_and_read_cache(tmp_path):
    """Compaction boundary in replayed JSONL emits synthetic compact_boundary into replay
    transcript so both read_cache and carry_result_shrink reset cleanly."""
    py1 = _valid_python_lines(183)
    raw_body = "\n".join(py1) + "\n"
    log = _write_transcript(tmp_path / "logs", [
        {"name": "Bash", "input": {"command": "sed -n '1,183p' src/engine.py"}, "output": raw_body},
        {"name": "Bash", "input": {"command": "sed -n '1,183p' src/engine.py"}, "output": raw_body},
        {"compact": True, "uuid": "cb_mid_session"},
        {"name": "Bash", "input": {"command": "sed -n '1,183p' src/engine.py"}, "output": raw_body},
    ])
    rt, evs = replay.read_run(log)
    home = tmp_path / "home"
    home.mkdir()
    stats, delivered = replay.run_tree(replay.Hooks(REPO, home, rt), evs, 1)
    row = stats.report()
    assert row["failed"] == 0 and row["other_denials"] == 0
    # Call 2 (pre-compaction repeat): shrunk!
    assert "lines omitted" in delivered[2][0]
    # Call 3 (post-compaction): MUST pass through verbatim!
    assert delivered[3][0] == raw_body
    assert "lines omitted" not in delivered[3][0]


def test_replay_vfs_python39_compat():
    """Verify scripts/replay_vfs.py compiles and imports cleanly under Python 3.9 if available."""
    py_bin = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    res = subprocess.run(
        [py_bin, "-I", "-S", "-B", "-c",
         f"import sys; sys.path.insert(0, {str(REPO / 'scripts')!r}); import replay_vfs; print('OK')"],
        capture_output=True, text=True, timeout=15,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "OK"
