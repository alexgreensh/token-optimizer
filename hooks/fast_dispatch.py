#!/usr/bin/env python3
"""Lean POSIX hook fast-dispatcher (Speed Steps 5-13).

Invoked by ``hooks/python-launcher.sh`` ahead of the 990-line ``hooks/run.py``
on trusted POSIX installs so ordinary hooks skip compiling 990 lines of
``__main__`` plus importing 1,887-line ``runtime_env.py``, 626-line
``plugin_env.py``, and 608-line ``module_runner.py``.

Preserves every security and behavioral invariant of ``run.py``:
  - strips ``''`` and ``'.'`` from ``sys.path`` (no hostile cwd imports)
  - enforces path confinement under ``plugin_root``
  - honors ``PYTHONPYCACHEPREFIX`` (even under ``-I``) and redirects git-worktree
    bytecode to ``~/.cache/token-optimizer/pycache`` while preserving precompiled
    stdlib ``.pyc`` files
  - enforces host disablement, Cowork stand-down, consent, and holdout
  - runs inside a private process group with SIGTERM/SIGINT ``killpg`` reaping
  - delegates immediately to ``run.py`` on any uncommon/remote/override/edge case.

Python 3.9 compatible, stdlib-only on the hot path.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time

if sys.version_info < (3, 9):
    sys.exit(0)

_STARTED_WALL = time.time()


def _fallback_to_run(run_py: str, argv_rest: list[str]) -> int:
    import runpy
    sys.argv = [run_py, *argv_rest]
    try:
        runpy.run_path(run_py, run_name="__main__")
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    return 0


def _preserve_stdlib_pyc() -> None:
    be = sys.modules.get("_frozen_importlib_external")
    if be is None or getattr(be, "_to_stdlib_pyc_wrapped", False):
        return
    orig = be.cache_from_source
    stdlib_root = os.path.dirname(os.__file__) + os.sep

    def _cfs(path, *args, **kwargs):
        if sys.pycache_prefix and isinstance(path, str) and path.startswith(stdlib_root):
            saved, sys.pycache_prefix = sys.pycache_prefix, None
            try:
                cand = orig(path, *args, **kwargs)
            finally:
                sys.pycache_prefix = saved
            if os.path.isfile(cand):
                return cand
        return orig(path, *args, **kwargs)

    be._to_stdlib_pyc_wrapped = True
    be.cache_from_source = _cfs
    iu = sys.modules.get("importlib.util")
    if iu is not None:
        iu.cache_from_source = _cfs


def _inside_git_work_tree(root: str) -> bool:
    cur = root
    for _ in range(64):
        if os.path.exists(os.path.join(cur, ".git")):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent
    return False


def _home_dir() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


def _configure_pycache(plugin_root: str) -> str:
    explicit = os.environ.get("PYTHONPYCACHEPREFIX", "").strip()
    if explicit:
        prefix = explicit if getattr(sys.flags, "isolated", 0) else ""
    elif _inside_git_work_tree(plugin_root):
        xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
        base = xdg if (xdg and os.path.isabs(xdg)) else os.path.join(_home_dir(), ".cache")
        prefix = os.path.join(base, "token-optimizer", "pycache")
    else:
        prefix = ""
    if prefix:
        _preserve_stdlib_pyc()
        sys.pycache_prefix = prefix
        os.environ["PYTHONPYCACHEPREFIX"] = prefix
    return prefix


def _read_json_small(path: str):
    try:
        st = os.stat(path)
        if st.st_size <= 0 or st.st_size > 1_048_576:
            return None
        with open(path, "rb") as fh:
            return json.loads(fh.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _runtime_base_dir(runtime: str) -> str:
    home = _home_dir()
    if runtime == "codex":
        raw = os.environ.get("CODEX_HOME", "").strip()
        if raw and os.path.isabs(raw):
            return raw
        return os.path.join(home, ".codex")
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if raw and os.path.isabs(raw):
        return raw
    return os.path.join(home, ".claude")


def _plugin_disabled_claude(claude_dir: str) -> bool:
    data = _read_json_small(os.path.join(claude_dir, "settings.json"))
    if not isinstance(data, dict):
        return False
    enabled = data.get("enabledPlugins")
    if not isinstance(enabled, dict):
        return False
    found_any = False
    for k, v in enabled.items():
        if isinstance(k, str) and (k == "token-optimizer" or k.startswith("token-optimizer@")):
            found_any = True
            if v is True:
                return False
    return found_any


def _fast_consent_ok(runtime: str) -> bool | None:
    """Return True if consent is clearly granted, False if clearly denied, None to fall back."""
    base = _runtime_base_dir(runtime)
    cfg = _read_json_small(os.path.join(base, "token-optimizer", "config.json"))
    if not isinstance(cfg, dict):
        return None
    if cfg.get("opted_out") is True:
        return False
    # Consent granted when either v5_welcome_shown or enterprise_consent_shown is True
    # and neither is explicitly False.
    v5 = cfg.get("v5_welcome_shown")
    ent = cfg.get("enterprise_consent_shown")
    if v5 is False or ent is False:
        return False
    if v5 is True or ent is True:
        return True
    return None


def _has_env_edge_case() -> bool:
    env = os.environ
    for k in (
        "CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID",
        "CLAUDE_CODE_CONTAINER_ID", "TOKEN_OPTIMIZER_CLOUD_KIT_VERSION",
        "TOKEN_OPTIMIZER_REMOTE_HOST", "TOKEN_OPTIMIZER_HOLDOUT",
        "TOKEN_OPTIMIZER_HOLDOUT_JOB", "TOKEN_OPTIMIZER_PYTHON",
        "CLAUDE_PLUGIN_DATA", "TOKEN_OPTIMIZER_PLUGIN_DATA",
        "HERMES_HOME", "COPILOT_HOME", "TOKEN_OPTIMIZER_COPILOT_HOME",
        "TOKEN_OPTIMIZER_CURSOR_HOME", "TOKEN_OPTIMIZER_ANTIGRAVITY_HOME",
        "GROK_HOME", "TOKEN_OPTIMIZER_GROK_HOME",
    ):
        if env.get(k, "").strip():
            return True
    for k in env:
        if k.startswith("OPENCODE"):
            return True
    return False


def _parent_start_stamp(ppid: int, scripts_dir: str) -> str | None:
    """Return parent process creation stamp to prevent PID-reuse attribution forgery."""
    if ppid <= 1:
        return None
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{ppid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                stat = fh.read()
            return stat.rsplit(")", 1)[1].split()[19]
        except (OSError, ValueError, IndexError):
            return None
    try:
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from process_identity import process_start
        return process_start(ppid)
    except Exception:
        return None


def _read_owned_json_small(path: str):
    """Read a small regular JSON file owned by current uid with no group/other write bits."""
    try:
        st = os.lstat(path)
        if (st.st_mode & 0o170000) != 0o100000 or (st.st_mode & 0o022) != 0:
            return None
        if st.st_uid != os.getuid() or st.st_size <= 0 or st.st_size > 65_536:
            return None
        with open(path, "rb") as fh:
            return json.loads(fh.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _write_anc_cache(cpath: str, record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(cpath), exist_ok=True, mode=0o700)
        tmp = f"{cpath}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(record, separators=(",", ":")))
            os.replace(tmp, cpath)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except OSError:
        pass


def _fast_runtime(plugin_root: str, scripts_dir: str) -> str | None:
    env = os.environ
    override = env.get("TOKEN_OPTIMIZER_RUNTIME", "").strip().lower()
    if override in ("claude", "codex"):
        return override
    if override:
        return None
    # Codex marketplace plugin path check (mirrors _codex_plugin_env_signal).
    if "/.codex/" in plugin_root.replace("\\", "/"):
        return "codex"
    if not env.get("CLAUDE_PLUGIN_ROOT"):
        return None
    # Check if opencode ancestor scan is disabled or cached negative.
    if not env.get("TOKEN_OPTIMIZER_NO_PROC_SCAN", "").strip():
        xdg = env.get("XDG_CACHE_HOME", "").strip()
        cbase = xdg if (xdg and os.path.isabs(xdg)) else os.path.join(_home_dir(), ".cache")
        cpath = os.path.join(cbase, "token-optimizer", "fast-anc.json")
        ppid = os.getppid()
        now = time.time()
        uid = os.getuid()
        cfg_dir = env.get("CLAUDE_CONFIG_DIR", "")
        try:
            pgid = os.getpgid(ppid) if ppid > 1 else -1
            sid = os.getsid(ppid) if ppid > 1 else -1
        except OSError:
            pgid = sid = -1

        cached = _read_owned_json_small(cpath)
        if (
            isinstance(cached, dict)
            and cached.get("v") == 2
            and cached.get("ppid") == ppid
            and cached.get("pgid") == pgid
            and cached.get("sid") == sid
            and cached.get("uid") == uid
            and cached.get("root") == plugin_root
            and cached.get("cfg") == cfg_dir
            and cached.get("pstart")
        ):
            age = now - float(cached.get("ts") or 0)
            if sys.platform.startswith("linux"):
                pstart_now = _parent_start_stamp(ppid, scripts_dir)
                if pstart_now is not None and cached.get("pstart") == pstart_now and 0 <= age < 300:
                    return "claude"
            elif 0 <= age < 60:
                # Within 60s of verified ancestor_snapshot on macOS: same
                # (ppid, pgid, sid, uid, root, cfg) skips ctypes/libproc load.
                return "claude"
            elif 60 <= age < 300:
                pstart_now = _parent_start_stamp(ppid, scripts_dir)
                if pstart_now is not None and cached.get("pstart") == pstart_now:
                    _write_anc_cache(cpath, {**cached, "ts": now})
                    return "claude"

        pstart = _parent_start_stamp(ppid, scripts_dir)
        try:
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import process_identity
            snap = process_identity.ancestor_snapshot(os.getpid())
            for cmd in snap.get("comms", {}).values():
                if os.path.basename(cmd).lower() in ("opencode", "opencode.exe"):
                    return None
            for args in snap.get("cmdlines", {}).values():
                if "opencode" in args.lower():
                    return None
            if pstart is not None and pgid >= 0 and sid >= 0:
                _write_anc_cache(cpath, {
                    "v": 2, "ppid": ppid, "pgid": pgid, "sid": sid, "uid": uid,
                    "root": plugin_root, "cfg": cfg_dir, "pstart": pstart, "ts": now,
                })
        except Exception:
            return None
    return "claude"


def _arm_process_group() -> bool:
    try:
        if os.getsid(0) != os.getpid():
            os.setsid()
    except OSError:
        return False

    def _cancel(signum, _frame):
        signal.signal(signum, signal.SIG_IGN)
        try:
            os.killpg(os.getpid(), signum)
        finally:
            os._exit(0)

    signal.signal(signal.SIGTERM, _cancel)
    signal.signal(signal.SIGINT, _cancel)
    return True


def main() -> int:
    # argv: [fast_dispatch.py, <run.py>, <script_rel>, *script_args]
    if len(sys.argv) < 3:
        return 0
    run_py = sys.argv[1]
    script_rel = sys.argv[2]
    script_args = sys.argv[3:]

    # Strip cwd entries immediately so hostile cwd modules can never shadow ours.
    sys.path[:] = [p for p in sys.path if p not in ("", ".")]

    # Bail to full run.py for custom site hooks or remote/holdout/multi-runtime edge cases.
    site = sys.modules.get("sitecustomize")
    if "usercustomize" in sys.modules or (
        site is not None and os.path.dirname(getattr(site, "__file__", "") or "") != os.path.dirname(os.__file__)
    ):
        return _fallback_to_run(run_py, sys.argv[2:])
    if os.name != "posix" or not sys.flags.utf8_mode or _has_env_edge_case():
        return _fallback_to_run(run_py, sys.argv[2:])

    if script_rel == "hooks/userpromptsubmit_runner.py":
        if os.environ.get("TOKEN_OPTIMIZER_HOOKS_USERPROMPTSUBMIT", "").strip() == "0":
            return 0

    if os.path.isabs(script_rel) or ".." in script_rel.replace("\\", "/").split("/"):
        return 0

    pr = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if pr and os.path.isdir(pr):
        root_raw = pr
    else:
        root_raw = os.path.dirname(os.path.dirname(os.path.abspath(run_py)))
    root_resolved = os.path.realpath(root_raw)
    candidate = os.path.realpath(os.path.join(root_resolved, script_rel))
    if not (candidate.startswith(root_resolved + os.sep) and os.path.isfile(candidate)):
        return 0

    # Sync with run.py: only inline-eligible scripts take the fast path.
    if script_rel not in (
        "hooks/precompact_runner.py",
        "hooks/posttooluse_runner.py",
        "hooks/sessionstart_runner.py",
        "hooks/userpromptsubmit_runner.py",
        "hooks/stop_runner.py",
        "skills/token-optimizer/scripts/read_cache.py",
        "skills/token-optimizer/scripts/codemap_hint.py",
        "skills/token-optimizer/scripts/codex_hook_bridge.py",
        "skills/token-optimizer/scripts/codex_command_compress.py",
        "skills/token-optimizer/scripts/measure.py",
    ):
        return _fallback_to_run(run_py, sys.argv[2:])

    # Configure bytecode prefix FIRST (preserving stdlib .pyc).
    _configure_pycache(root_resolved)
    os.environ["TOKEN_OPTIMIZER_HOOK_STARTED_WALL"] = repr(_STARTED_WALL)
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"

    scripts_dir = os.path.join(root_resolved, "skills", "token-optimizer", "scripts")
    hooks_dir = os.path.join(root_resolved, "hooks")

    runtime = _fast_runtime(root_resolved, scripts_dir)
    if runtime is None:
        return _fallback_to_run(run_py, sys.argv[2:])

    # Confinement guard for the active runtime's home override.
    if runtime == "codex":
        codex_raw = os.environ.get("CODEX_HOME", "").strip()
        if codex_raw:
            try:
                home_real = os.path.realpath(_home_dir())
                cand = os.path.expanduser(codex_raw)
                cand_real = os.path.realpath(cand)
                if (
                    not os.path.isabs(cand)
                    or os.path.islink(cand)
                    or (cand_real != home_real and not cand_real.startswith(home_real + os.sep))
                ):
                    return _fallback_to_run(run_py, sys.argv[2:])
            except OSError:
                return _fallback_to_run(run_py, sys.argv[2:])
    elif runtime == "claude":
        claude_raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        if claude_raw:
            try:
                cand = os.path.expanduser(claude_raw)
                if not os.path.isabs(cand) or os.path.islink(cand) or not os.path.isdir(cand):
                    return _fallback_to_run(run_py, sys.argv[2:])
            except OSError:
                return _fallback_to_run(run_py, sys.argv[2:])

    if runtime == "claude" and _plugin_disabled_claude(_runtime_base_dir("claude")):
        return 0

    is_exempt = script_rel in (
        "hooks/userpromptsubmit_runner.py",
        "hooks/sessionstart_runner.py",
    ) or any(a in ("ensure-health", "consent", "v5") for a in script_args[:2])

    if not is_exempt:
        consent = _fast_consent_ok(runtime)
        if consent is False:
            return 0
        if consent is None:
            return _fallback_to_run(run_py, sys.argv[2:])

    os.environ["TOKEN_OPTIMIZER_RUNTIME"] = runtime

    # Holdout control-arm check (matches module_runner.prepare_holdout).
    snap_env = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    if snap_env and os.path.exists(os.path.join(snap_env, "holdout.paused")):
        return 0
    if os.path.exists(os.path.join(_runtime_base_dir(runtime), "token-optimizer", "holdout.paused")):
        return 0
    if os.path.exists(os.path.join(_runtime_base_dir(runtime), "_backups", "token-optimizer", "holdout.paused")):
        return 0
    if not snap_env and os.path.isfile(os.path.join(_runtime_base_dir(runtime), "plugins", "installed_plugins.json")):
        try:
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import hook_state_markers
            if (hook_state_markers.fast_snapshot_dir(runtime) / "holdout.paused").exists():
                return 0
        except Exception:
            pass

    # Record parent pid/start for session-end-flush (Stop defers until flush spawn).
    if script_args[:1] == ["session-end-flush"]:
        pid = os.getppid()
        os.environ["TOKEN_OPTIMIZER_HOOK_PARENT_PID"] = str(pid)
        os.environ.pop("TOKEN_OPTIMIZER_HOOK_PARENT_START", None)
        if pid > 1:
            try:
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                from process_identity import process_start
                stamp = process_start(pid)
                if stamp and os.getppid() == pid:
                    os.environ["TOKEN_OPTIMIZER_HOOK_PARENT_START"] = stamp
            except Exception:
                pass

    if not _arm_process_group():
        return _fallback_to_run(run_py, sys.argv[2:])

    sys.dont_write_bytecode = False

    # Direct fast-paths that need neither module_runner nor heavy modules:
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    # 1. Constant-time CwdChanged / read_cache --clear --quiet
    if (
        script_rel == "skills/token-optimizer/scripts/read_cache.py"
        and "--clear" in script_args
        and os.environ.get("TOKEN_OPTIMIZER_LEGACY_FAST_RESET", "") != "1"
    ):
        try:
            import hook_fast_reset
            if hook_fast_reset.handle_cli_clear(script_args):
                return 0
        except Exception:
            pass

    # 1b. Lean PreToolUse Read router
    if (
        script_rel == "skills/token-optimizer/scripts/read_cache.py"
        and script_args == ["--quiet"]
    ):
        try:
            import hook_read_fast
            return int(hook_read_fast.handle_pretool_read(script_args) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 1c. Lean PostToolUse & PostToolUseFailure router
    if script_rel == "hooks/posttooluse_runner.py" and not script_args:
        try:
            import hook_posttool_fast
            return int(hook_posttool_fast.main(hooks_dir) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 2. Consolidated PreCompact runner
    if script_rel == "hooks/precompact_runner.py":
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        try:
            import precompact_runner
            return int(precompact_runner.main() or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 2b. Lean PostCompact / quality-cache --force --quiet (no measure import)
    if (
        script_rel == "skills/token-optimizer/scripts/measure.py"
        and script_args[:1] == ["quality-cache"]
        and "--force" in script_args
        and "--quiet" in script_args
        and os.environ.get("TOKEN_OPTIMIZER_LEGACY_QUALITY_CACHE", "") != "1"
    ):
        try:
            import hook_quality_fast
            return int(hook_quality_fast.handle_cli(script_args[1:]) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 2c. Lean SessionStart & UserPromptSubmit routers (Claude & Codex, no measure import)
    if (
        script_rel == "hooks/sessionstart_runner.py"
        and not script_args
        and os.environ.get("TOKEN_OPTIMIZER_LEGACY_LIFECYCLE", "") != "1"
    ):
        try:
            import hook_lifecycle_fast
            return int(hook_lifecycle_fast.handle_session_start(hooks_dir, runtime=runtime) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    if (
        script_rel == "hooks/userpromptsubmit_runner.py"
        and not script_args
        and os.environ.get("TOKEN_OPTIMIZER_LEGACY_LIFECYCLE", "") != "1"
    ):
        try:
            import hook_lifecycle_fast
            return int(hook_lifecycle_fast.handle_user_prompt_submit(hooks_dir, runtime=runtime) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 2d. Lean Stop, SessionEnd, and StopFailure handlers (Claude & Codex, no measure import)
    if (
        script_rel == "hooks/stop_runner.py"
        and not script_args
        and os.environ.get("TOKEN_OPTIMIZER_LEGACY_CHECKPOINT", "") != "1"
    ):
        try:
            import hook_checkpoint_fast
            return int(hook_checkpoint_fast.handle_stop_or_session_end(scripts_dir, hooks_dir, runtime=runtime) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    if (
        script_rel == "skills/token-optimizer/scripts/measure.py"
        and script_args[:1] == ["compact-capture"]
        and "--trigger" in script_args
        and os.environ.get("TOKEN_OPTIMIZER_LEGACY_CHECKPOINT", "") != "1"
    ):
        try:
            import hook_checkpoint_fast
            if "stop-failure" in script_args:
                return int(hook_checkpoint_fast.handle_stop_failure(runtime=runtime) or 0)
            if "--quiet" in script_args:
                return int(hook_checkpoint_fast.handle_compact_capture_cli(script_args[1:], runtime=runtime) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    if (
        script_rel == "skills/token-optimizer/scripts/measure.py"
        and script_args[:1] == ["checkpoint-trigger"]
        and "--quiet" in script_args
        and os.environ.get("TOKEN_OPTIMIZER_LEGACY_CHECKPOINT", "") != "1"
    ):
        try:
            import hook_checkpoint_fast
            return int(hook_checkpoint_fast.handle_checkpoint_trigger(script_args[1:], runtime=runtime) or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 3. Codex SubagentStart / SubagentStop (lean O(delta) path, no runtime_env/measure import)
    if (
        script_rel == "skills/token-optimizer/scripts/codex_hook_bridge.py"
        and script_args in (["subagent-start"], ["subagent-stop"])
    ):
        try:
            import hook_state_markers
            payload = hook_state_markers.read_stdin_json(65536)
            sid = hook_state_markers._safe_sid(str(payload.get("session_id") or ""))[:128] or "unknown"
            base = os.path.join(_runtime_base_dir("codex"), "token-optimizer")
            os.makedirs(base, exist_ok=True, mode=0o700)
            log_path = os.path.join(base, f"codex-subagents-{sid}.jsonl")
            ev_kind = "start" if script_args[0] == "subagent-start" else "stop"
            line = (json.dumps({"event": ev_kind, "ts": time.time()}) + "\n").encode("utf-8")
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
            if ev_kind == "start":
                from pathlib import Path
                open_count = hook_state_markers.subagent_count_incremental(
                    Path(log_path), Path(log_path).with_suffix(".state.json")
                )
                if open_count >= 8:
                    print(json.dumps({
                        "continue": True,
                        "hookSpecificOutput": {
                            "hookEventName": "SubagentStart",
                            "additionalContext": (
                                f"[Token Optimizer] {open_count} subagents are running concurrently. "
                                "Each carries its own context and token cost - consider closing finished "
                                "agents or consolidating work to reduce sprawl."
                            ),
                        },
                    }))
            return 0
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 3b. Codex PreToolUse Bash (direct dispatch without module_runner)
    if (
        script_rel == "skills/token-optimizer/scripts/codex_command_compress.py"
        and script_args == ["--quiet"]
    ):
        sys.argv = ["codex_command_compress", "--quiet"]
        try:
            import codex_command_compress
            return int(codex_command_compress.main() or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 3c. Claude SubagentStart codemap_hint (direct dispatch without module_runner)
    if script_rel == "skills/token-optimizer/scripts/codemap_hint.py" and not script_args:
        try:
            import hook_state_markers
            if not hook_state_markers.fast_v5_flag("v5_codemap_hint", "TOKEN_OPTIMIZER_CODEMAP_HINT", default=False):
                return 0
            import codemap_hint
            return int(codemap_hint.main() or 0)
        except SystemExit:
            return 0
        except BaseException:
            return 0

    # 4. All other inline scripts run through module_runner in-process
    # (exact same behavior as run.py._dispatch_here, zero extra process).
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    sys.argv = [
        os.path.join(hooks_dir, "module_runner.py"),
        os.path.dirname(candidate),
        os.path.splitext(os.path.basename(candidate))[0],
        *script_args,
    ]
    try:
        import module_runner
        module_runner.main()
    except SystemExit:
        pass
    except BaseException:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
