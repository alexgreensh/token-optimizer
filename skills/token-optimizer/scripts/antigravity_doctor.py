#!/usr/bin/env python3
"""Token Optimizer — Google Antigravity readiness doctor.

Per-check readiness report with fix hints (R17). The Antigravity data plane is
read-only and version-volatile, so the doctor names exactly which source is
ready and which needs a fix rather than a single pass/fail.

Checks:
  agy binary on PATH + version
  Antigravity home + the three surface directories
  plugin directory + hooks.json shape + payload completeness
  plugin enabled state in config.json (read-only)
  consent record present
  conversation store readable + decodable on the newest database per surface
  conversation summaries database readable per surface
  dashboard daemon port (24847)

Usage:
    python3 antigravity_doctor.py [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))

import adapter_hook_command  # noqa: E402
from runtime_env import antigravity_home, measure_cli as _measure_cli, with_measure_cli as _hint  # noqa: E402

DAEMON_PORT = 24847
_VERSION_TIMEOUT_SECONDS = 5


def _is_windows() -> bool:
    return os.name == "nt"


def _check(status: str, name: str, detail: str, hint: str = "") -> dict:
    out = {"status": status, "name": name, "detail": detail}
    if hint:
        out["hint"] = hint
    return out


def _measure_cli_current_python(*args: str) -> str:
    command = _measure_cli(*args)
    generic, sep, rest = command.partition(" ")
    interpreter = os.path.basename(sys.executable)
    if sep and interpreter and generic in {"python", "python3"}:
        return f"{interpreter} {rest}"
    return command


def _binary_checks() -> list:
    checks = []
    override = os.environ.get("TOKEN_OPTIMIZER_ANTIGRAVITY_BIN", "").strip()
    if override:
        if not os.path.isabs(override):
            checks.append(
                _check(
                    "fail",
                    "agy binary",
                    f"TOKEN_OPTIMIZER_ANTIGRAVITY_BIN ({override!r}) is not an absolute path.",
                    "Set it to the absolute path of the agy binary.",
                )
            )
            return checks
        try:
            from antigravity_install import _py_path_is_trusted
        except Exception:
            _py_path_is_trusted = None
        if _py_path_is_trusted is None or not _py_path_is_trusted(override):
            checks.append(
                _check(
                    "fail",
                    "agy binary",
                    f"TOKEN_OPTIMIZER_ANTIGRAVITY_BIN ({override}) failed the trust check "
                    "(must be under a system prefix or user-owned and not group/other-writable).",
                    "Point it at a trusted agy binary, or unset to resolve `agy` from PATH.",
                )
            )
            return checks
        exe = override
        source = f"{exe} (override)"
    else:
        exe = shutil.which("agy")
        if not exe:
            checks.append(
                _check(
                    "fail",
                    "agy binary",
                    "`agy` not found on PATH.",
                    "Install Antigravity (https://antigravity.google/), or set "
                    "TOKEN_OPTIMIZER_ANTIGRAVITY_BIN to its location.",
                )
            )
            return checks
        source = exe

    version = ""
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=_VERSION_TIMEOUT_SECONDS,
        )
        first = (proc.stdout or proc.stderr or "").strip().splitlines()
        version = first[0] if first else ""
    except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError):
        version = ""
    if version:
        checks.append(_check("ok", "agy binary", f"{source} — {version}"))
    else:
        checks.append(
            _check(
                "warn",
                "agy binary",
                f"{source} found but version not detected.",
                "Run `agy --version` manually; auth may be required.",
            )
        )
    return checks


def _home_checks() -> list:
    checks = []
    root = antigravity_home()
    if not root.exists():
        checks.append(
            _check(
                "fail",
                "Antigravity home",
                f"{root} does not exist.",
                "Run `agy` once so it creates its home, then re-run install.",
            )
        )
        return checks
    checks.append(_check("ok", "Antigravity home", str(root)))

    try:
        from antigravity_state import surface_dirs
    except Exception:
        checks.append(
            _check("warn", "surface directories", "antigravity_state unavailable.")
        )
        return checks
    surfaces = surface_dirs(root)
    present = sorted(s for s, _ in surfaces)
    if not present:
        checks.append(
            _check(
                "warn",
                "surface directories",
                "none of antigravity-cli / antigravity / antigravity-ide exist yet.",
                "Run an Antigravity CLI/app/IDE session first.",
            )
        )
    else:
        checks.append(_check("ok", "surface directories", ", ".join(present)))
    return checks


def _plugin_checks() -> list:
    checks = []
    try:
        from antigravity_install import plugin_dir as _plugin_dir, _PAYLOAD_MODULES
    except Exception:
        checks.append(
            _check("warn", "plugin directory", "antigravity_install unavailable.")
        )
        return checks

    pdir = _plugin_dir(antigravity_home())
    if not pdir.is_dir():
        checks.append(
            _check(
                "warn",
                "plugin directory",
                f"{pdir} missing.",
                _hint("Run `python3 measure.py antigravity-install`."),
            )
        )
        return checks

    hooks_path = pdir / "hooks.json"
    if not hooks_path.is_file():
        checks.append(
            _check(
                "fail",
                "plugin hooks",
                f"{hooks_path} missing.",
                _hint("Re-run `python3 measure.py antigravity-install` to rewrite it."),
            )
        )
    else:
        try:
            config = json.loads(hooks_path.read_text(encoding="utf-8"))
            group = config.get("token-optimizer") if isinstance(config, dict) else None
            events = sorted(group.keys()) if isinstance(group, dict) else []
            # PreToolUse is POSIX-only (the bash rewrite never runs on
            # Windows). A Windows install that still carries it keeps working
            # but is reported below so a reinstall removes it.
            stale_windows_pre_tool = _is_windows() and "PreToolUse" in events
            expected = {"PreInvocation", "Stop"} | (set() if _is_windows() else {"PreToolUse"})
            if stale_windows_pre_tool:
                expected.add("PreToolUse")
            if not expected <= set(events):
                raise ValueError(f"missing events: {sorted(expected - set(events))}")
            # Every hook must call the bridge inside this plugin dir. Installs
            # before 5.13.63 named a temporary staging dir that no longer exists.
            bridge = str(pdir / "antigravity_hook_bridge.py")
            spellings = adapter_hook_command.path_spellings(bridge)
            for name in sorted(expected):
                entries = group.get(name) or []
                handlers = [h for e in entries if isinstance(e, dict)
                            for h in (e.get("hooks") if isinstance(e.get("hooks"), list) else [e])]
                cmds = [h.get("command", "") for h in handlers if isinstance(h, dict)]
                if not any(isinstance(c, str) and any(s in c for s in spellings) for c in cmds):
                    raise ValueError(f"{name} hook does not call {bridge}")
            if stale_windows_pre_tool:
                reinstall = _measure_cli_current_python("antigravity-install")
                checks.append(
                    _check(
                        "warn",
                        "plugin hooks",
                        f"{hooks_path} still registers PreToolUse, which is no "
                        "longer installed on Windows.",
                        _hint(f"Re-run `{reinstall}` to remove it."),
                    )
                )
            else:
                checks.append(
                    _check(
                        "ok", "plugin hooks", f"{hooks_path} (events: {', '.join(events)})"
                    )
                )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            checks.append(
                _check(
                    "fail",
                    "plugin hooks",
                    f"{hooks_path} invalid: {exc}.",
                    _hint("Re-run `python3 measure.py antigravity-install` to rewrite it."),
                )
            )

    missing = [m for m in _PAYLOAD_MODULES if not (pdir / m).is_file()]
    if missing:
        checks.append(
            _check(
                "warn",
                "plugin payload",
                f"Missing module(s): {', '.join(missing)}.",
                _hint("Re-run `python3 measure.py antigravity-install` to refresh the payload."),
            )
        )
    else:
        checks.append(_check("ok", "plugin payload", f"{pdir} (complete)"))
    return checks


def _config_enabled_check() -> list:
    root = antigravity_home()
    config_path = root / "config" / "config.json"
    if not config_path.is_file():
        return [
            _check(
                "ok",
                "plugin enabled",
                f"{config_path} absent (plugins enabled by default)",
            )
        ]
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return [
            _check(
                "warn", "plugin enabled", f"{config_path} unreadable (read-only check)."
            )
        ]
    plugins = config.get("plugins") if isinstance(config, dict) else None
    entry = plugins.get("token-optimizer") if isinstance(plugins, dict) else None
    enabled = entry.get("enabled") if isinstance(entry, dict) else None
    if enabled is False:
        return [
            _check(
                "fail",
                "plugin enabled",
                f"{config_path} marks plugins.token-optimizer.enabled = false.",
                "Run `agy plugin enable token-optimizer` to re-enable.",
            )
        ]
    return [_check("ok", "plugin enabled", f"{config_path} (enabled or default)")]


def _consent_check() -> list:
    try:
        from antigravity_install import data_dir as _data_dir
    except Exception:
        return [_check("warn", "consent record", "antigravity_install unavailable.")]
    config_path = _data_dir(antigravity_home()) / "config.json"
    try:
        if not config_path.is_file():
            return [
                _check(
                    "warn",
                    "consent record",
                    f"{config_path} missing — bridge and rollup are inert.",
                    "Run `bash install.sh --antigravity` to record consent.",
                )
            ]
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        ok = bool(isinstance(cfg, dict) and cfg.get("antigravity_consent"))
        if ok and cfg.get("enterprise_consent_shown") is False:
            return [
                _check(
                    "warn",
                    "consent record",
                    f"{config_path} records an opt-out — bridge and rollup are inert.",
                    f"Run `{_measure_cli_current_python('consent', '--grant')}` to turn them back on.",
                )
            ]
    except (OSError, json.JSONDecodeError, ValueError):
        ok = False
    if ok:
        return [_check("ok", "consent record", str(config_path))]
    return [
        _check(
            "warn",
            "consent record",
            f"{config_path} does not record antigravity_consent.",
            "Run `bash install.sh --antigravity` to record consent.",
        )
    ]


def _conversation_store_checks() -> list:
    checks = []
    try:
        from antigravity_state import surface_dirs, read_conversation
        from antigravity_proto import DECODER_VERSION
    except Exception:
        checks.append(
            _check("warn", "conversation store", "antigravity_state unavailable.")
        )
        return checks

    root = antigravity_home()
    any_surface = False
    for surface, surface_path in surface_dirs(root):
        conv_dir = surface_path / "conversations"
        if not conv_dir.is_dir():
            continue
        any_surface = True
        try:
            dbs = sorted(
                conv_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True
            )
        except OSError:
            dbs = []
        if not dbs:
            checks.append(
                _check(
                    "warn",
                    f"conversation store ({surface})",
                    f"{conv_dir} has no conversation databases yet.",
                    "Run an Antigravity session on this surface.",
                )
            )
            continue
        newest = dbs[0]
        session = read_conversation(newest, surface=surface)
        if session is None:
            checks.append(
                _check(
                    "warn",
                    f"conversation store ({surface})",
                    f"newest database {newest.name} unreadable (no gen_metadata or not SQLite).",
                    "Run an Antigravity session, then re-check.",
                )
            )
            continue
        total = len(session["generations"]) + session["undecodable_rows"]
        detail = (
            f"{len(dbs)} database(s); newest {newest.name}: "
            f"{len(session['generations'])} decodable, {session['undecodable_rows']} undecodable "
            f"of {total} gen_metadata rows"
        )
        if session["undecodable_rows"]:
            checks.append(
                _check(
                    "warn",
                    f"conversation store ({surface})",
                    detail + ".",
                    f"Decoder is {DECODER_VERSION}; update Token Optimizer if Antigravity changed "
                    "gen_metadata field numbers.",
                )
            )
        else:
            checks.append(_check("ok", f"conversation store ({surface})", detail))
    if not any_surface:
        checks.append(
            _check(
                "warn",
                "conversation store",
                "no surface directories with conversations/ found.",
            )
        )
    return checks


def _summaries_checks() -> list:
    checks = []
    try:
        from antigravity_state import surface_dirs, read_summaries
    except Exception:
        checks.append(
            _check("warn", "summaries database", "antigravity_state unavailable.")
        )
        return checks
    root = antigravity_home()
    surfaces = surface_dirs(root)
    for surface, surface_path in surfaces:
        db_path = surface_path / "conversation_summaries.db"
        if not db_path.is_file():
            checks.append(
                _check(
                    "warn",
                    f"summaries database ({surface})",
                    f"{db_path} absent.",
                    "Run an Antigravity session; summaries seed automatically.",
                )
            )
            continue
        summaries = read_summaries(surface_path)
        checks.append(
            _check(
                "ok",
                f"summaries database ({surface})",
                f"{len(summaries)} conversation summary row(s)",
            )
        )
    if not surfaces:
        checks.append(
            _check("warn", "summaries database", "no surface directories to inspect.")
        )
    return checks


def _daemon_check() -> dict:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            in_use = sock.connect_ex(("127.0.0.1", DAEMON_PORT)) == 0
    except OSError:
        in_use = False
    if in_use:
        return _check("ok", "dashboard daemon", f"port {DAEMON_PORT} serving")
    return _check(
        "ok",
        "dashboard daemon",
        f"port {DAEMON_PORT} free (daemon not running — optional)",
    )


def _bridge_selftest_check() -> dict:
    """Invoke the installed bridge once with an empty payload.

    File-and-key validation above cannot catch a wrong interpreter, a stale
    payload import, or a crash-on-startup: the only proof a hook can fire is
    running it. The bridge must exit 0 (fail-open contract) and emit valid
    JSON on stdout.
    """
    try:
        from antigravity_install import plugin_dir as _plugin_dir
    except Exception:
        return _check("warn", "bridge self-test", "antigravity_install unavailable.")
    bridge = _plugin_dir(antigravity_home()) / "antigravity_hook_bridge.py"
    if not bridge.is_file():
        return _check(
            "warn",
            "bridge self-test",
            f"{bridge} missing.",
            _hint("Run `python3 measure.py antigravity-install`."),
        )
    try:
        env = {
            **os.environ,
            "TOKEN_OPTIMIZER_RUNTIME": "antigravity",
            # Probe the SAME home this doctor run is validating, never
            # whatever the subprocess would resolve on its own.
            "TOKEN_OPTIMIZER_ANTIGRAVITY_HOME": str(antigravity_home()),
        }
        proc = subprocess.Popen(
            [sys.executable, str(bridge), "pre-tool-use"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            stdout, stderr = proc.communicate(input="{}", timeout=15)
        except subprocess.SubprocessError:
            proc.kill()
            proc.wait()
            raise
        proc.stdout = stdout
        proc.stderr = stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return _check(
            "fail",
            "bridge self-test",
            f"invocation failed: {exc}.",
            _hint("Re-run `python3 measure.py antigravity-install` to refresh the payload."),
        )
    if proc.returncode != 0:
        return _check(
            "fail",
            "bridge self-test",
            f"exit {proc.returncode} (stderr: {proc.stderr.strip()[:200]}).",
            _hint("Re-run `python3 measure.py antigravity-install` to refresh the payload."),
        )
    out = (proc.stdout or "").strip()
    try:
        reply = json.loads(out) if out else None
    except (json.JSONDecodeError, ValueError):
        return _check(
            "fail",
            "bridge self-test",
            f"stdout is not valid JSON; the host would read the hook as "
            f"malformed (stdout: {out[:200]!r}).",
            _hint("Re-run `python3 measure.py antigravity-install` to refresh the payload."),
        )
    # agy denies a PreToolUse reply that has no "decision", so a bare {} or
    # empty stdout blocks every shell command even though it is valid JSON.
    if not (isinstance(reply, dict) and reply.get("decision")):
        return _check(
            "fail",
            "bridge self-test",
            f"PreToolUse reply has no decision; agy treats that as deny and "
            f"blocks every run_command (stdout: {out[:200]!r}).",
            _hint("Re-run `python3 measure.py antigravity-install` to refresh the payload."),
        )
    detail = (
        "exit 0, bridge probe carries a decision"
        if _is_windows()
        else "exit 0, PreToolUse reply carries a decision"
    )
    return _check("ok", "bridge self-test", detail)


def run_checks() -> list:
    checks = []
    checks.extend(_binary_checks())
    checks.extend(_home_checks())
    checks.extend(_plugin_checks())
    checks.extend(_config_enabled_check())
    checks.extend(_consent_check())
    checks.extend(_conversation_store_checks())
    checks.extend(_summaries_checks())
    checks.append(_daemon_check())
    checks.append(_bridge_selftest_check())
    return checks


_BADGES = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]"}


def _print_text(checks: list) -> None:
    # Banner and summary are ASCII-only on purpose: measure.py re-execs into
    # UTF-8 mode, but the doctor can also be invoked directly by a hook or
    # shell whose stdout is an ANSI codepage. An em-dash there mojibakes into a
    # replacement glyph, so keep the two stable lines safe for every console.
    print("Token Optimizer - Google Antigravity doctor")
    print()
    for c in checks:
        print(f"  {_BADGES.get(c['status'], '[?]   ')} {c['name']}: {c['detail']}")
        if c.get("hint"):
            print(f"         fix: {c['hint']}")
    fails = sum(1 for c in checks if c["status"] == "fail")
    warns = sum(1 for c in checks if c["status"] == "warn")
    print()
    print(f"  {len(checks)} checks - {fails} fail, {warns} warn")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    checks = run_checks()
    if args.json:
        print(json.dumps(checks, indent=1))
    else:
        _print_text(checks)
    return 1 if any(c["status"] == "fail" for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
