#!/usr/bin/env python3
"""Token Optimizer — JCode doctor.

Read-only checks, no process spawns, no network:

1. jcode home and ``config.toml`` resolve and parse.
2. ``[hooks]`` ``turn_end`` / ``session_start`` / ``session_end`` each hold a
   Token Optimizer command whose python and bridge files exist.
3. ``JCODE_HOOK_*`` env overrides in this shell (they win over config.toml in
   jcode, so a set one hides our hook) and ``JCODE_HOOKS_DISABLED``.
4. Evidence the hooks fire: latest ``turn_end`` row and session events.
5. The session store: how many sessions carry jcode's ``token_usage``.

Exit code: 0 when every check passes, 1 when any fails, 2 on bad usage.

Usage:
    python3 jcode_doctor.py [--home DIR] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import time
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import jcode_install as inst  # noqa: E402
import jcode_session as sess  # noqa: E402
import jcode_state as state  # noqa: E402


def _check(name, ok, detail, level=None):
    return {"name": name, "status": level or ("pass" if ok else "fail"), "detail": detail}


def run_checks(home: Path | None = None, env=None, now=None) -> list:
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    home = home if home is not None else state.jcode_home()
    try:
        home = state.pin_home(home)  # the same real root install bound the bridge to
    except state.ContainmentError as exc:
        return [_check("jcode home", False, str(exc))]
    checks = [_check("jcode home", home.is_dir(), str(home))]
    bridge = inst.bridge_path(home)

    cfg = state.config_path(home)
    hooks = {}
    try:
        text, _mode = inst._read_config(home, cfg)
        doc = inst._toml_loads(text) if text else {}
        hooks = doc.get("hooks", {}) if isinstance(doc.get("hooks", {}), dict) else {}
        checks.append(_check("config.toml", bool(text), str(cfg) if text else f"{cfg} missing"))
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        checks.append(_check("config.toml", False, f"{cfg}: {exc}"))

    for event in inst.EVENTS:
        try:
            commands = inst._as_list(event, hooks.get(event))
        except RuntimeError as exc:
            checks.append(_check(f"hook {event}", False, str(exc)))
            continue
        ours = [c for c in commands if inst.is_ours(c, bridge, event)]
        if not ours:
            checks.append(_check(f"hook {event}", False, "no Token Optimizer command; run jcode_install.py install"))
            continue
        try:
            argv = shlex.split(ours[0])
        except ValueError:
            argv = []
        files_ok = len(argv) >= 3 and Path(argv[0]).is_file() and Path(argv[1]).is_file() and argv[2] == event
        checks.append(_check(f"hook {event}", files_ok,
                             ours[0] if files_ok else f"command points at missing files: {ours[0]}"))
        override = inst.ENV_OVERRIDES[event]
        if override in env:
            checks.append(_check(f"env {override}", False,
                                 "set in this shell; jcode uses it instead of config.toml", level="warn"))

    if env.get("JCODE_HOOKS_DISABLED"):
        checks.append(_check("JCODE_HOOKS_DISABLED", False,
                             "set in this shell; jcode started from here runs no hooks", level="warn"))

    turns, with_usage, last, unreadable = 0, 0, None, None
    try:
        for r in state.ledger_iter(home):  # streamed: a large ledger is counted, not dropped
            if r.get("event") == "turn_end" and state.valid_ts(r.get("ts")):
                turns += 1
                last = r["ts"] if last is None else max(last, r["ts"])
                with_usage += isinstance(r.get("usage"), dict)
    except state.UnreadableError as exc:
        unreadable = str(exc)
    except state.ContainmentError as exc:
        checks.append(_check("data folder", False, str(exc)))
        turns = 0
    try:
        events = state.read_jsonl(state.data_dir(home) / state.EVENTS_NAME, home=home)
    except state.ContainmentError:
        events = []
    if unreadable:
        checks.append(_check("turn_end ledger", False, f"could not be read: {unreadable}"))
    elif turns:
        checks.append(_check("turn_end ledger", True,
                             f"{turns} turns, {with_usage} with token usage; last {int((now - last) // 60)} min ago"))
    else:
        checks.append(_check("turn_end ledger", False,
                             "no turns recorded yet; finish one jcode turn after install", level="warn"))
    checks.append(_check("session events", bool(events),
                         f"{len(events)} session_start/session_end rows" if events else "none recorded yet",
                         level=None if events else "warn"))

    snapshots = sess.iter_snapshots(home)
    with_usage = 0
    for snapshot in snapshots[-50:]:
        summary = sess.read_session(snapshot, home=home)
        if summary and summary["requests"]:
            with_usage += 1
    checks.append(_check("session store", bool(snapshots),
                         f"{len(snapshots)} sessions in {state.sessions_dir(home)}; "
                         f"{with_usage} of the latest {min(50, len(snapshots))} carry token_usage"
                         if snapshots else f"no sessions in {state.sessions_dir(home)}",
                         level=None if snapshots else "warn"))
    return checks


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check Token Optimizer's JCode wiring.")
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    checks = run_checks(home=args.home)
    failed = any(c["status"] == "fail" for c in checks)
    if args.json:
        print(json.dumps({"ok": not failed, "checks": checks}, indent=2))
    else:
        print("Token Optimizer — JCode doctor")
        for c in checks:
            print(f"  [{c['status'].upper():4}] {c['name']}: {c['detail']}")
        print("Not wired on JCode: bash output compression, read cache, context injection "
              "(see jcode/README.md).")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
