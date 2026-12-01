"""Fire a registered hook command the way the host does (POSIX shell)."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


def run_shell(command: str, env: dict, cwd: Path, payload: dict | None = None,
              timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/sh", "-c", command], input=json.dumps(payload or {}, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, cwd=str(cwd), timeout=timeout)


def run_hook(command: str, env: dict, cwd: Path, payload: dict, tries: int = 4) -> subprocess.CompletedProcess:
    """One hook call. The PostToolUse runner may print nothing when it ran out of
    time (2.5 s in all, 0.625 s for the compression) and then says so on stderr;
    on a slow machine that is the product working. Wait for a call it had time
    for. Silence without that line is returned as is, for the test to judge."""
    for left in range(tries - 1, -1, -1):
        proc = run_shell(command, env, cwd, payload)
        if not left or proc.stdout.strip() or payload.get("hook_event_name") != "PostToolUse" \
                or not re.search(r"bash_compress_hook budget|hook budget exceeded", proc.stderr):
            return proc
