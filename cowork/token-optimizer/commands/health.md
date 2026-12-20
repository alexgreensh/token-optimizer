---
description: Checks running Claude Code or Codex sessions, finds zombies, and offers a safe cleanup. Use when sessions feel stuck or many are open.
---

# Session Health Check

Run a session health check and help the user manage running sessions safely.

## Steps

1. Resolve measure.py path:
```bash
RUNTIME="${TOKEN_OPTIMIZER_RUNTIME:-}"
if [ -z "$RUNTIME" ]; then
  case "${CLAUDE_PLUGIN_ROOT:-}:${CLAUDE_PLUGIN_DATA:-}" in
    "${CODEX_HOME:-$HOME/.codex}"/plugins/*|*:"${CODEX_HOME:-$HOME/.codex}"/plugins/*) RUNTIME="codex" ;;
  esac
  if [ -n "$RUNTIME" ]; then :
  elif [ -n "$CLAUDE_PLUGIN_ROOT" ] || [ -n "$CLAUDE_PLUGIN_DATA" ]; then
    RUNTIME="claude"
  elif [ -n "$OPENCODE" ] || [ -n "$OPENCODE_BIN" ] || [ -n "$OPENCODE_CONFIG_DIR" ] || [ -n "$OPENCODE_CONFIG" ]; then
    RUNTIME="opencode"
  elif [ -n "$CODEX_HOME" ]; then
    RUNTIME="codex"
  elif [ -n "$HERMES_HOME" ]; then
    RUNTIME="hermes"
  elif [ -n "$COPILOT_HOME" ] || [ -n "$TOKEN_OPTIMIZER_COPILOT_HOME" ]; then
    RUNTIME="copilot"
  elif [ -n "$TOKEN_OPTIMIZER_CURSOR_HOME" ]; then
    RUNTIME="cursor"
  elif [ -n "$TOKEN_OPTIMIZER_ANTIGRAVITY_HOME" ]; then
    RUNTIME="antigravity"
  elif [ -n "$GROK_HOME" ] || [ -n "$TOKEN_OPTIMIZER_GROK_HOME" ]; then
    RUNTIME="grok"
  elif [ -n "$CLAUDECODE" ] || [ -n "$CLAUDE_CODE_ENTRYPOINT" ] || [ -n "$CLAUDE_CODE_SESSION_ID" ]; then
    RUNTIME="claude"
  elif [ -d "$HOME/.config/opencode" ] && [ ! -d "$HOME/.codex" ]; then
    RUNTIME="opencode"
  elif [ -d "$HOME/.codex" ]; then
    RUNTIME="codex"
  else
    RUNTIME="claude"
  fi
fi
# Locate the newest installed copy.
MEASURE_PY=""; TO_LAUNCHER=""; _best_ver=""
while IFS= read -r _cand; do
  [ -f "$_cand" ] || continue
  _root="$(cd -P -- "$(dirname -- "$_cand")/../../.." 2>/dev/null && pwd)"
  _ver="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$_root/.claude-plugin/plugin.json" 2>/dev/null | head -1)"
  [ -n "$_ver" ] || _ver="0.0.0"
  if [ -z "$_best_ver" ] || [ "$(printf '%s\n%s\n' "$_ver" "$_best_ver" | sort -t. -k1,1n -k2,2n -k3,3n -k4,4n | tail -n1)" = "$_ver" ]; then
    _best_ver="$_ver"; MEASURE_PY="$_cand"; TO_LAUNCHER="$_root/hooks/python-launcher.sh"
  fi
done <<EOF
$(find -L "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/cache" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/token-optimizer" "$HOME/.claude/skills" "$HOME/.claude/plugins/cache" "$HOME/.codex/skills" "$HOME/.codex/plugins/cache" "$HOME/.config/opencode/plugins/cache" "$HOME/.config/opencode/plugins" -type f -name measure.py -path '*token-optimizer*/scripts/measure.py' 2>/dev/null)
EOF
if [ -z "$MEASURE_PY" ]; then echo "[Error] measure.py not found. Is Token Optimizer installed?"; exit 1; fi
[ -f "$TO_LAUNCHER" ] || TO_LAUNCHER=""
# Check the host before exporting a shell guess that could override Python.
_resolver="${MEASURE_PY%/*}/runtime_env.py"
if [ -n "$TO_LAUNCHER" ]; then
  _host="$(bash "$TO_LAUNCHER" "$_resolver")" || exit 1
else
  _host="$(python3 "$_resolver")" || exit 1
fi
[ -n "$_host" ] || exit 1
if [ "$_host" = claude ] && [ "$RUNTIME" != claude ]; then
  echo "Runtime mismatch. Check the active profile." >&2
  exit 1
fi
RUNTIME="$_host"
export TOKEN_OPTIMIZER_RUNTIME="$RUNTIME"
```

2. Run (use the resolved `$RUNTIME` — never hardcode a runtime; under OpenCode this
   keeps the session scan scoped to OpenCode and never reaches into `~/.claude`):
   - Claude Code plugin: `bash "$CLAUDE_PLUGIN_ROOT/hooks/python-launcher.sh" "$MEASURE_PY" health`
   - Codex / OpenCode / standalone: `TOKEN_OPTIMIZER_RUNTIME="$RUNTIME" bash "$TO_LAUNCHER" "$MEASURE_PY" health`
     (only if `$TO_LAUNCHER` is empty, fall back to `TOKEN_OPTIMIZER_RUNTIME="$RUNTIME" python3 "$MEASURE_PY" health` — the bare-python3 form flashes a console window on Windows)

3. Present results clearly. For each session show: PID, elapsed time, version, and flags (STALE >24h, ZOMBIE >48h, OUTDATED, HEADLESS, TERMINAL, DESKTOP, UNVERIFIED, ORPHAN). For an ORPHAN session also show "terminal gone; started <age> ago".

4. Preview with the resolved command and `kill-stale --hours 24 --dry-run` or `--hours 48` for the longer threshold. The CLI default is 12 hours. Selection uses idle time, falling back to process age only when records are absent. Labels alone do not select processes.

5. **Never auto-kill.** Show every candidate and wait for explicit approval of that whole list. DESKTOP, HEADLESS and UNVERIFIED processes stay protected. On macOS and Linux, `kill-stale --include-orphans --dry-run` includes abandoned terminals **and** eligible ordinary terminals. Never use it for orphans alone. For a subset use the host's process manager. The CLI rejects `--pid`.

   Repeat the same options, replacing `--dry-run` with `--confirm TOKEN` from that preview. Changed processes or activity require another preview. Codex processes can host several tasks and cannot be terminated here.

6. If no stale or zombie sessions found, say: "All sessions look healthy. Your oldest is Xh old."
