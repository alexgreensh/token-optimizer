"""Find a session-specific counterfactual auto-compaction threshold.

``resolve(model, largest)`` (optional) returns the user's effective compaction
settings for a model as ``{"tokens", "model_window"}`` (env >
modelSettings.autoCompactWindow > autoCompactWindow > model default, see
_measure/audit._resolve_compact_window). Without it, a context-size heuristic
stands in: 1M window when the session passed 200K, else 200K.
"""
import json
import os
import re

# Claude Code's own ("auto") window on current native 1M models since 2.1.334. It
# compacts at about 367K of it. code.claude.com/docs/en/model-config, issue #396.
TUNED_WINDOW = 400_000
_SUFFIXED = re.compile(r"^\+?(\d+(?:\.\d+)?)([km])$", re.I)
_NATIVE_1M = re.compile(r"^claude-(?:fable|mythos|opus|sonnet|haiku)(?!-4-6)(?:-|$)")


def _version(text):
    found = re.match(r"(\d+)[.-](\d+)[.-](\d+)", str(text or ""))
    return tuple(map(int, found.groups())) if found else None


def host_version(env):
    """The Claude Code version AI_AGENT names, or None."""
    return _version(str((env or {}).get("AI_AGENT") or "").replace("claude-code_", "claude-code-", 1).partition("claude-code-")[2])


def env_window(facade, raw, env):
    """CLAUDE_CODE_AUTO_COMPACT_WINDOW in tokens; "400k" and "1M" count since Claude Code 2.1.304."""
    found = _SUFFIXED.match(str(raw or "").strip())
    if found and (host_version(env) or (9,)) >= (2, 1, 304):
        return int(float(found.group(1)) * (1_000 if found.group(2) in "kK" else 1_000_000)) or None
    return facade._parse_compact_window_value(raw)


def percent(facade, env):
    """CLAUDE_AUTOCOMPACT_PCT_OVERRIDE as the host reads it (parseFloat: "50.5" and "50%" count), or None."""
    found = facade._HOST_FLOAT_PREFIX_RE.match(str(env.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE") or "").strip())
    try:
        value = float(found.group(0)) if found else 0
    except ValueError:
        return None
    return value if 1 <= value < 100 else None


def default_window(facade, model, env, pct):
    """Where a 1M model compacts with no window set. Before 2.1.334, on the 4.6
    models and with a percentage set, Claude Code still counts from the full 1M."""
    full = pct is not None or (host_version(env) or (9,)) < (2, 1, 334) or "-4-6" in facade._canonical_compact_model_id(model)
    return 967_000 if full else facade._COMPACT_WINDOW_1M_DEFAULT


def _transcript_version(path):
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 1_048_576))
            rows = stream.read().split(b"\n")
    except (OSError, TypeError, ValueError):
        return None
    for row in reversed(rows):
        if b'"version"' in row:
            try:
                found = _version(json.loads(row).get("version"))
            except (ValueError, AttributeError):
                continue
            if found:
                return found
    return None


def tuned_window(facade, model, resolved, path):
    """400K when this session certainly compacts by Claude Code's own default, else None.

    For display only. None (unknown or old version, another model, a window the
    user set, auto-compaction off) means: show Claude Code's own percentage.
    """
    if (resolved.get("user_override") or int(resolved.get("model_window") or 0) < 1_000_000
            or not _NATIVE_1M.match(facade._canonical_compact_model_id(model))
            or (_transcript_version(path) or host_version(facade._compact_window_env()) or (0,)) < (2, 1, 334)
            or auto_compact_off(facade)):
        return None
    return TUNED_WINDOW


def auto_compact_off(facade):
    try:
        for name in ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT"):
            if str(facade._resolve_feature_env(name) or "").strip().lower() in ("1", "true", "yes", "on"):
                return True
        return (facade._read_settings_json()[0] or {}).get("autoCompactEnabled") is False
    except Exception:
        return True  # unknown: Claude Code's own number stands



def _scan(path, prompt_tokens):
    observed = []
    largest = 0
    model = None
    with open(path, encoding="utf-8", errors="replace") as stream:
        for line in stream:
            # Both record kinds name themselves; the rest need no JSON parse.
            if '"assistant"' not in line and "compact_boundary" not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict) or record.get("isSidechain"):
                continue
            meta = record.get("compactMetadata")
            if (record.get("type") == "system" and record.get("subtype") == "compact_boundary"
                    and isinstance(meta, dict) and meta.get("trigger") == "auto"):
                value = meta.get("preTokens")
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                    observed.append(value)
            elif record.get("type") == "assistant":
                message = record.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
                if isinstance(usage, dict):
                    largest = max(largest, prompt_tokens(usage))
                    model = message.get("model") or model
    return observed, largest, model


def _resolved(largest, model, resolve, key):
    if resolve is not None:
        try:
            value = (resolve(model, largest) or {}).get(key)
            if isinstance(value, (int, float)) and value > 0:
                return int(value)
        except Exception:
            pass
    return (967000 if largest > 367000 else 367000) if largest > 200000 else 167000


def threshold(path, prompt_tokens, resolve=None):
    try:
        observed, largest, model = _scan(path, prompt_tokens)
    except OSError:
        return None, None
    if observed:
        return min(observed), "observed_auto"
    return _resolved(largest, model, resolve, "tokens"), "fallback"


def window_limit(path, prompt_tokens, resolve=None):
    """Hard ceiling: the session model's context window, ignoring observed compactions."""
    try:
        _observed, largest, model = _scan(path, prompt_tokens)
    except OSError:
        return None
    return _resolved(largest, model, resolve, "model_window")


def window_for(context_tokens, model=None, resolve=None):
    """Context-window ceiling for a session that reached ``context_tokens``."""
    return _resolved(int(context_tokens or 0), model, resolve, "model_window")


def compaction_window(context_tokens, model=None, resolve=None):
    """The user's effective auto-compaction point for a session's model."""
    return _resolved(int(context_tokens or 0), model, resolve, "tokens")
