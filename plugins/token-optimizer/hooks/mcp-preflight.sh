# Sourced by hooks/python-launcher.sh on exact PreToolUse MCP preflight calls:
#   "$D/hooks/run.py" skills/token-optimizer/scripts/refetch_guard.py --quiet
#
# Emits the neutral PreToolUse envelope and exits 0 without starting Python
# whenever host-disable, Cowork stand-down, consent, and holdout guards are
# provably satisfied. Returns 0 (falling through to Python) on any condition
# that cannot be safely established without Python's JSON parser.

_mcp_stat_token() {
    local _p="$1" _out="" _rest="" _m="" _c=""
    if [ ! -f "$_p" ] || [ -L "$_p" ]; then
        _MCP_STAT="absent"
        return 0
    fi
    case "${OSTYPE-}" in
        darwin*) _out=$(stat -f '%d:%i:%z:%Fm:%Fc' "$_p" 2>/dev/null) || return 1 ;;
        linux*)
            # Ubuntu 26.04's stat rounds %.9Y to microseconds. The digits in %y are exact.
            _out=$(stat -c '%d:%i:%s:%Y|%Z|%y|%z' "$_p" 2>/dev/null) || return 1
            _rest="${_out#*|*|}"; _m="${_rest%%|*}"; _m="${_m#*.}"; _c="${_rest#*|}"; _c="${_c#*.}"
            _rest="${_out#*|}"
            _out="${_out%%|*}.${_m%% *}:${_rest%%|*}.${_c%% *}"
            ;;
        *)       return 1 ;;
    esac
    [ -n "$_out" ] || return 1
    _MCP_STAT="$_out"
    return 0
}

_mcp_drain_stdin() {
    local LC_ALL=C
    local _t=1 _max=1048576 _total=0 _chunk="" _rc=0 _start=$SECONDS
    [ "${BASH_VERSINFO[0]:-3}" -ge 4 ] && _t=0.5
    while [ "$_total" -lt "$_max" ]; do
        [ $((SECONDS - _start)) -ge 5 ] && break
        _chunk=""
        _rc=0
        IFS= read -r -t "$_t" -n 65536 -d "" _chunk || _rc=$?
        if [ "$_rc" -gt 128 ]; then
            break
        fi
        _total=$((_total + ${#_chunk}))
        if [ "$_rc" -ne 0 ]; then
            break
        fi
        if [ "${#_chunk}" -eq 0 ]; then
            _total=$((_total + 1))
        fi
    done
}

_mcp_preflight_try() {
    # Native POSIX only; Windows/MSYS keeps the Python launcher path.
    case "${OSTYPE-}" in
        darwin*|linux*) ;;
        *) return 0 ;;
    esac

    local _run_py="${1-}"
    case "$_run_py" in
        */hooks/run.py) ;;
        *) return 0 ;;
    esac
    [ -r "$_run_py" ] || exit 0

    local _root="${_run_py%/hooks/run.py}"
    [ -f "$_root/skills/token-optimizer/scripts/refetch_guard.py" ] || return 0

    # Escape hatches, profiling, and debug logging stay on Python.
    [ -z "${PYTHONPROFILEIMPORTTIME-}" ] || return 0
    [ -z "${TOKEN_OPTIMIZER_MCP_PREFLIGHT_PYTHON-}" ] || return 0
    case "${TOKEN_OPTIMIZER_DEBUG-}" in
        ""|0|false|FALSE|False|no|NO|No) ;;
        *) return 0 ;;
    esac

    # Non-Claude runtimes, CLAUDE_PLUGIN_DATA identity resolution, and CODEX_HOME
    # consent routing fall back to Python.
    case "${TOKEN_OPTIMIZER_RUNTIME-}" in
        ""|claude|CLAUDE|Claude) ;;
        *) return 0 ;;
    esac
    [ -z "${CLAUDE_PLUGIN_DATA-}" ] || return 0
    [ -z "${CODEX_HOME-}" ] || return 0

    # Holdout experiment active -> fall back to Python for exact assignment/bypass.
    [ -z "${TOKEN_OPTIMIZER_HOLDOUT-}" ] || return 0
    [ -z "${TOKEN_OPTIMIZER_HOLDOUT_JOB-}" ] || return 0
    local _snap="${TOKEN_OPTIMIZER_SNAPSHOT_DIR-}"
    if [ -z "$_snap" ]; then
        [ -n "${HOME-}" ] || return 0
        _snap="${HOME%/}/.token-optimizer"
    else
        case "$_snap" in
            "~"*) return 0 ;;
        esac
    fi
    [ ! -f "${_snap%/}/holdout.paused" ] || return 0

    # Resolve Claude config dir (mirrors run.py:_claude_settings_path).
    local _claude_dir=""
    if [ -n "${CLAUDE_CONFIG_DIR-}" ]; then
        case "$CLAUDE_CONFIG_DIR" in
            "~"*) return 0 ;;
            /*)
                if [ -d "$CLAUDE_CONFIG_DIR" ] && [ ! -L "$CLAUDE_CONFIG_DIR" ]; then
                    _claude_dir="${CLAUDE_CONFIG_DIR%/}"
                fi ;;
        esac
    fi
    if [ -z "$_claude_dir" ]; then
        [ -n "${HOME-}" ] || return 0
        _claude_dir="${HOME%/}/.claude"
    fi

    local _settings="$_claude_dir/settings.json"
    local _config="$_claude_dir/token-optimizer/config.json"
    local _ok=0

    # Tier A (zero forks): settings.json absent/symlink -> host cannot disable
    # or trigger Cowork stand-down. Consent is either absent (fail-open) or the
    # strict all-true flat consent object with enterprise_consent_shown present.
    if [ ! -f "$_settings" ] || [ -L "$_settings" ]; then
        if [ ! -f "$_config" ] || [ -L "$_config" ]; then
            _ok=1
        else
            local _cfg=""
            IFS= read -r -d '' -n 4096 _cfg < "$_config" || :
            local _pat='^[[:space:]]*\{[[:space:]]*"[A-Za-z0-9_]+"[[:space:]]*:[[:space:]]*true([[:space:]]*,[[:space:]]*"[A-Za-z0-9_]+"[[:space:]]*:[[:space:]]*true)*[[:space:]]*\}[[:space:]]*$'
            if [[ $_cfg =~ $_pat ]] && [[ $_cfg == *'"enterprise_consent_shown"'* ]]; then
                _ok=1
            fi
        fi
    fi

    # Tier B: stat-validated stamp written by run.py after real Python json.loads().
    if [ "$_ok" -eq 0 ]; then
        local _cbase=""
        if [ -n "${XDG_CACHE_HOME-}" ]; then
            case "$XDG_CACHE_HOME" in
                /*) _cbase="${XDG_CACHE_HOME%/}" ;;
            esac
        fi
        if [ -z "$_cbase" ] && [ -n "${HOME-}" ]; then
            case "$HOME" in
                /*) _cbase="${HOME%/}/.cache" ;;
            esac
        fi
        local _cdir="${_cbase}/token-optimizer/mcp-preflight"
        if [ -n "$_cbase" ] && [ -d "$_cdir" ] && [ ! -L "$_cdir" ] && [ -O "$_cdir" ]; then
            local _ck_raw="" _ck_a="" _ck_b="" _ck_rest=""
            _ck_raw=$(printf '%s\n%s' "$_root" "$_claude_dir" | cksum 2>/dev/null) || _ck_raw=""
            read -r _ck_a _ck_b _ck_rest <<< "$_ck_raw"
            if [ -n "$_ck_a" ] && [ -n "$_ck_b" ]; then
                local _stamp="$_cdir/allow-v1-${_ck_a}-${_ck_b}.stamp"
                if [ -f "$_stamp" ] && [ ! -L "$_stamp" ] && [ -O "$_stamp" ]; then
                    local _line=""
                    IFS= read -r _line < "$_stamp" || _line=""
                    local _st_settings="" _st_config="" _st_plugin="" _st_market="" _remote="0"
                    if _mcp_stat_token "$_settings"; then _st_settings="$_MCP_STAT"
                        if _mcp_stat_token "$_config"; then _st_config="$_MCP_STAT"
                            if _mcp_stat_token "$_root/.claude-plugin/plugin.json"; then _st_plugin="$_MCP_STAT"
                                if _mcp_stat_token "$_root/.claude-plugin/marketplace.json"; then _st_market="$_MCP_STAT"
                                    case "${CLAUDE_CODE_REMOTE-}" in
                                        1|true|TRUE|True|yes|YES|Yes|on|ON|On) _remote="1" ;;
                                    esac
                                    [ -n "${CLAUDE_CODE_CONTAINER_ID-}" ] && _remote="1"
                                    local _expected
                                    printf -v _expected 'ALLOW\t%s\t%s\t%s\t%s\t%s\t%s' \
                                        "$_root" "$_st_settings" "$_st_config" "$_st_plugin" "$_st_market" "$_remote"
                                    if [ "$_line" = "$_expected" ]; then
                                        _ok=1
                                    fi
                                fi
                            fi
                        fi
                    fi
                fi
            fi
        fi
    fi

    [ "$_ok" -eq 1 ] || return 0

    _mcp_drain_stdin
    printf '{"hookSpecificOutput": {"hookEventName": "PreToolUse"}}\n' || :
    exit 0
}

_mcp_preflight_try "$@"
