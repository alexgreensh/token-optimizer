---
description: Preview safe savings changes and apply them after approval.
---

# Apply safe savings

Run this Bash block to preview the plan. Keep the command prefix from stderr and the exact `token` from the JSON for the approval step.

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
if [ -n "$TO_LAUNCHER" ]; then
  TO_CMD=(bash "$TO_LAUNCHER" "$MEASURE_PY")
else
  TO_CMD=(python3 "$MEASURE_PY")
fi
printf 'Command prefix: ' >&2
printf '%q ' "${TO_CMD[@]}" >&2
printf '\n' >&2
"${TO_CMD[@]}" apply-safe --json
```

Stop on failure or an empty selection. Show the runtime, profile, project, exact source and selected changes. Identify user settings that affect other projects. Mark unpriced items. An item with `default_selected` false is not part of a plain approval: read its `basis` to the user word for word, and apply it only if they choose it by name (`--only`). Wait for an explicit yes to this exact list.

Use the same environment and directory. Run the saved prefix followed by `apply-safe --yes --token '<token>'`. For a subset, preview with `--only 'id,id'` and repeat that option on approval. Any change requires a new preview and consent.

Report the receipt's item results, including any failures. For any receipt ID returned, give the undo command using the same prefix followed by `apply-safe --undo '<receipt_id>'`, with the actual receipt ID. Leave undo for the user to request.
