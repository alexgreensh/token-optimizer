"""Answers for the dashboard page: turn a feature on or off and say truthfully what happened.

Used by the command line and by both dashboard servers. Every answer is
(done, message), and "done" is read back from the settings, never assumed.
"""
import contextlib
import io
import os
import sys
import time

# A person waits for this one, so it may wait longer than a hook does.
PERSON_WAIT_S = 3.0


def _in_settings(facade, var):
    """(path, value) for each Claude Code settings file that sets `var`."""
    seen = set()
    for path in facade._settings_env_paths():
        real = os.path.realpath(path)
        if real in seen:  # started in the home folder: the project file is the global one
            continue
        seen.add(real)
        loaded = facade._load_settings_file(path)
        env = loaded.get("env") if isinstance(loaded, dict) else None
        if isinstance(env, dict) and env.get(var) is not None:
            yield path, str(env[var])


def lock_of(facade, name):
    """Why the saved choice does not decide this feature, or None when it does."""
    var = facade.V5_FEATURES[name]["env_var"]
    if facade._resolve_feature_env(var) is None:
        return None
    process = os.environ.get(var)
    found = list(_in_settings(facade, var))
    ours = len(found) == 1 and os.path.realpath(found[0][0]) == os.path.realpath(facade.SETTINGS_PATH)
    if ours and process in (None, found[0][1]):
        return {"var": var, "place": "~/.claude/settings.json", "in_file": True,
                "can_unlock": facade.detect_runtime() == "claude"}  # the only runtime that may write this file
    home = os.path.expanduser("~")
    files = [str(path).replace(home, "~", 1) for path, _value in found]
    place = " and ".join(files) or "the environment of the app that started this"
    return {"var": var, "place": place, "in_file": bool(files), "can_unlock": False}


def states(facade):
    """What a page needs to show each switch as it is now."""
    return {name: {key: info[key] for key in ("enabled", "source", "locked_by") if key in info}
            for name, info in facade._get_v5_feature_status().items()}


def lists(facade):
    """The skills and MCP servers as they are now, or None when they cannot be read."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # the answer on stdout is one JSON object
            now = facade._collect_management_data()
        return {part: now[part] for part in ("skills", "mcp_servers")}
    except Exception:
        return None


def _store(facade, key, value, wait):
    stop = time.monotonic() + wait
    while True:
        try:
            if facade._write_config_flag(key, value) and facade._read_config_flag(key) == value:
                return True
        except (OSError, ValueError):
            return False
        if time.monotonic() >= stop:
            return False
        time.sleep(0.05)


def keep_choice(facade, key, value):
    """Save a yes or no given on the command line. Says so when it did not land."""
    if _store(facade, key, value, 0.5):
        return True
    print(f"[Token Optimizer] This choice was not saved: {facade.CONFIG_PATH} is busy or not writable. Run it again.",
          file=sys.stderr)
    return False


def _unlock(facade, var):
    from config_mutation import mutate_config

    def drop(data, _text):
        env = data.get("env")
        if not isinstance(env, dict) or var not in env:
            return False
        del env[var]
        return True

    if not mutate_config(facade, "claude", drop, allow_removing_keys={f"env.{var}"}):
        return False
    os.environ.pop(var, None)
    return True


def save(facade, name, enabled, *, unlock=False, wait=PERSON_WAIT_S):
    """Save the choice. With unlock, also remove the settings line that overrides it."""
    feature = facade.V5_FEATURES.get(name)
    if not feature:
        return False, f"There is no feature called {name}."
    if name == "keepwarm":
        return False, "Keep-warm has its own controls: measure.py keepwarm-decide status"
    label, enabled = feature["label"], bool(enabled)
    lock = lock_of(facade, name)
    if lock and not (unlock and lock["can_unlock"]):
        return False, f"Nothing changed. {label} is set by {lock['var']} in {lock['place']}, which wins over this switch."
    # Saved first: if the second step fails, the settings line still decides, as before.
    if not _store(facade, feature["config_key"], enabled, wait):
        return False, f"Could not save {label}. Nothing changed. Check that {facade.CONFIG_PATH} can be written, then try again."
    if lock and not _unlock(facade, lock["var"]):
        return False, f"Could not change {lock['place']}, so {lock['var']} still decides {label}. Try again."
    if facade._is_v5_feature_enabled(name) is not enabled:
        return False, f"{label} was saved, but another setting still decides it."
    message = f"{label} is {'on' if enabled else 'off'}."
    if lock:
        message += " Sessions that are already open keep the old setting."
    return True, message


def session_turns(facade, raw_path):
    """(HTTP status, body) for a page that asks for one session's turns. Only logs under projects/ are read."""
    if not raw_path or not isinstance(raw_path, str):
        return 400, {"ok": False, "msg": "No session was named."}
    try:
        path = facade.Path(raw_path).expanduser().resolve()
        path.relative_to((facade.CLAUDE_DIR / "projects").resolve())
    except (ValueError, OSError, RuntimeError):
        return 403, {"ok": False, "msg": "This session's log is outside the Claude Code projects folder."}
    if not path.is_file():
        return 404, {"ok": False, "msg": "This session's log is no longer on this computer."}
    return 200, {"ok": True, "turns": facade.parse_session_turns(path)}


def command(facade, args):
    """`v5 states`, `v5 turns <log>` and `v5 enable|disable <feature> --json [--unlock]`: one JSON answer."""
    if args[0] == "states":
        return {"ok": True, "v5_features": states(facade), "manage": lists(facade)}
    name = args[1] if len(args) > 1 else ""
    if args[0] == "turns":
        code, reply = session_turns(facade, name)
        return {**reply, "code": code}
    ok, message = save(facade, name, args[0] == "enable", unlock="--unlock" in args)
    return {"ok": ok, "msg": message, "v5_features": states(facade)}
