#!/usr/bin/env bash
# Locate a usable Python 3 interpreter and exec it with the given arguments.
# Survives:
#   - macOS / Linux (python3 on PATH)
#   - Windows python.org installs at spaced paths like "C:\Program Files\Python313\"
#   - Windows py-launcher-only installs (py -3)
#   - Windows Store Python (real installs proven alive via a flash-free
#     GUI-twin proof-of-life probe, console --version probe as the fallback
#     authority; non-functional AppExecutionAlias stubs skipped automatically)
# On Windows (Git Bash/MSYS), exec prefers the GUI-subsystem twin over the
# console binary to avoid the per-hook console-window flash and orphaned
# conhost.exe: python.exe/python3.exe swap to pythonw.exe, and py.exe (the
# py-launcher) swaps to pyw.exe beside it, so py-launcher-only installs no
# longer flash. See _maybe_swap_to_pythonw for the constraints.
# Exits 127 with a diagnostic message if none found.

# Bash runs a script while it reads it. If a plugin update is replacing this
# file, a half-written one would end in a syntax error, exit 2, which a host
# reads as "block". So: only a whole file runs, and only our own exec'd Python
# may end with anything but 0 (a successful exec never runs this trap).
trap 'exit 0' EXIT
# $(<file) reads it at once; `read -d ''` goes byte by byte, 30 ms more per hook.
{ _self=$(<"$0"); } 2>/dev/null || :
case "$_self" in *"# end of python-launcher"*) ;; "#!/usr/bin/env bash"*) exit 0 ;; esac
unset _self

set -eu
# A failed `exec` (bad shebang, file gone between discovery and exec, ENOEXEC)
# must return to the caller instead of terminating the shell non-zero, so
# discovery can advance to the next candidate and the launcher keeps its
# exit-0 guarantee (see HOOK-SAFETY at the bottom). `execfail` is half of that;
# _try_exec below is the other half.
shopt -s execfail

# MCP PreToolUse fast path: emit the neutral response without starting Python
# when host-disable, Cowork stand-down, consent, and holdout guards are provably
# satisfied. Returns cleanly to fall through to Python on any uncertainty.
if [ "$#" -eq 3 ] && [ "${2-}" = "skills/token-optimizer/scripts/refetch_guard.py" ] && [ "${3-}" = "--quiet" ]; then
    _mcp_fast="${0%/*}/mcp-preflight.sh"
    if [ -r "$_mcp_fast" ]; then
        { _mcp_code=$(<"$_mcp_fast"); } 2>/dev/null || :
        # Only a whole file: a half-written one is a syntax error under set -e.
        case "$_mcp_code" in *"
_mcp_preflight_try \"\$@\""*) eval "$_mcp_code" ;; esac
        unset _mcp_code
    fi
fi

# The same text as in hooks.json (tests/test_hook_start_guard.py compares them).
_TO_START='import sys;exec("a=sys.argv[1:];c=None\nwhile a and a[0].endswith((\"/fast_dispatch.py\",\"/run.py\")):\n try:\n  with open(a[0],\"rb\") as f: s=f.read()\n  if not s: raise ValueError\n  c=compile(s,a[0],\"exec\");break\n except (OSError,SyntaxError,ValueError): a=a[1:]\nif c is None: sys.exit(0)\nsys.argv=a;__file__=a[0]\nif not sys.flags.isolated and not getattr(sys.flags,\"safe_path\",0): sys.path[0]=a[0].rpartition(\"/\")[0]\ntry: exec(c)\nexcept Exception:\n if s.rstrip().endswith(b\"main())\"): raise\n sys.exit(0)")'

# _try_exec <interpreter> [args...] -- exec, returning 1 if the exec fails.
# bash 3.2 (macOS /bin/bash) exits the shell on a failed `exec` whenever errexit
# is on, even with execfail and even when the call sits in an `||` list. So
# errexit is dropped for the exec itself and restored on the only path that
# returns (a failed exec). A successful exec never returns.
_try_exec() {
    local _arg script="" _skip_next=0
    local _i=0
    for _arg in "$@"; do
        _i=$((_i + 1))
        [ "$_i" -gt 1 ] || continue
        if [ "$_skip_next" -eq 1 ]; then
            _skip_next=0
            continue
        fi
        case "$_arg" in
            -X) _skip_next=1; continue ;;
            -3|-S|-I|-E|-s) continue ;;
            *) script="$_arg"; break ;;
        esac
    done
    # Python exits 2 on a missing script, and a host reads 2 as "block".
    case "$script" in
        hooks/run.py|*[/\\]hooks[/\\]run.py) [ -r "$script" ] || exit 0 ;;
    esac
    # The file can still go between that check and Python opening it. _TO_START
    # opens it inside Python, where a missing or half-written one ends in 0.
    case "${OSTYPE-}:$script" in
        darwin*:*/hooks/run.py|linux*:*/hooks/run.py|darwin*:*/hooks/fast_dispatch.py|linux*:*/hooks/fast_dispatch.py)
            set -- "${@:1:$((_i - 1))}" -c "$_TO_START" "${@:$_i}" ;;
    esac
    set +e
    exec "$@"
    set -e
    return 1
}

# Lean POSIX fast path: runs BEFORE parsing the 500+ lines of Windows/cache
# discovery below and uses pure bash builtins (ZERO forks, ZERO subshells).
# Only shortcuts when no explicit override is set and the FIRST python3 on PATH
# is a trusted system binary; shims, overrides, Windows and CLI commands fall
# through to the full ladder. Uses `-S -I -X utf8` when PYTHONPATH/PYTHONSTARTUP
# are unset so hooks skip site.py/user-site and hostile env injection.
if [ "$#" -ge 2 ] && [ -z "${TOKEN_OPTIMIZER_PYTHON:-}" ]; then
    case "${1-}" in
        */hooks/run.py)
            [ -r "$1" ] || exit 0
            case "${OSTYPE-}" in
                darwin*|linux*)
                    _fp_ifs=$IFS _fp_py=""
                    IFS=:
                    for _fp_d in ${PATH:-}; do
                        [ -n "$_fp_d" ] || _fp_d="."
                        if [ -x "$_fp_d/python3" ] && [ ! -d "$_fp_d/python3" ]; then
                            _fp_py="$_fp_d/python3"
                            break
                        fi
                    done
                    IFS=$_fp_ifs
                    case "$_fp_py" in
                        /usr/bin/python3|/usr/local/bin/python3|/opt/homebrew/bin/python3|/home/linuxbrew/.linuxbrew/bin/python3)
                            if [ -f "$_fp_py" ] && [ -s "$_fp_py" ]; then
                                export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
                                _fp_fast="${1%/*}/fast_dispatch.py"
                                if [ -z "${PYTHONPATH:-}" ] && [ -z "${PYTHONSTARTUP:-}" ]; then
                                    if [ -r "$_fp_fast" ]; then
                                        _try_exec "$_fp_py" -S -I -X utf8 "$_fp_fast" "$@" || :
                                    fi
                                    _try_exec "$_fp_py" -S -I -X utf8 "$@" || :
                                else
                                    _try_exec "$_fp_py" -X utf8 "$@" || :
                                fi
                            fi ;;
                    esac ;;
            esac ;;
    esac
fi
# Extglob enables +([0-9]) in the version-number case patterns below so
# the glob is anchored to the path-component boundary. Without it, * in a
# case pattern crosses / and Python[23]* matches Python3-evil/python.exe.
shopt -s extglob

# Known-safe prefixes for Python interpreter binaries.
# Binaries outside these directories are rejected even if on PATH.
# This prevents a compromised PATH entry from hijacking the interpreter.
# All prefixes are hardcoded (not derived from PATH-controlled binaries
# like `brew --prefix`, which would be circular trust).
_SAFE_PREFIXES="/usr/bin /usr/local/bin /opt/homebrew/bin /opt/homebrew/opt /home/linuxbrew/.linuxbrew/bin"

# _canonicalize_dir <dir> -> canonical absolute path via $_CANON_DIR
#
# `cd -P` resolves every symlink level portably (no realpath/readlink -f, which
# are absent or inconsistent on older macOS and MSYS). The old $(cd ...; pwd -P)
# form forked a bash subshell per call -- a whole process each on MSYS -- so
# this runs the builtin `cd` in a plain if-block (no subshell). That makes the
# jump visible to the whole launcher, and the launcher then `exec`s the hook
# interpreter, so the caller's state is put back before returning: the working
# directory (the hook must run in the project the host launched it from, not in
# the plugin's hooks/ dir), $PWD (logical, as the host had it) and OLDPWD
# (restored, or left unset if it was unset -- never exported as an empty string).
#
# `builtin cd` everywhere: a user who exports a `cd` shell function (the classic
# "cd then ls" wrapper; bash imports it from the environment) would otherwise
# have it run here, and whatever it prints would land in the hook's stdout ahead
# of the hook's own output (it used to be captured by the old $(...) form).
#
# Never leave a directory we cannot return to: if the start dir was removed
# (worktree cleanup), lost its +x bit, or its path no longer leads back to the
# same directory, the jump would be one-way and the interpreter would wake up
# inside the plugin's hooks/ dir with a PWD that points there. In that case skip
# the canonicalisation (callers treat failure as "cache off for this run").
# `-ef` is a builtin test (no fork) that follows symlinks, so a logical $PWD
# through a symlink still passes.
_canonicalize_dir() {
    local _start=$PWD _had_old=${OLDPWD+x} _oldpwd=${OLDPWD:-} _rc=1
    if [ -n "$_start" ] && [ -d "$_start" ] && [ -x "$_start" ] && [ "$_start" -ef . ]; then
        :
    else
        return 1
    fi
    if CDPATH='' builtin cd -P -- "$1" 2>/dev/null; then
        _CANON_DIR=$PWD
        _rc=0
        # Best effort: if the start dir vanished or lost +x there is nothing
        # better to restore, and the launcher must still never abort (set -e).
        CDPATH='' builtin cd -- "$_start" 2>/dev/null || :
    fi
    if [ -n "$_had_old" ]; then OLDPWD=$_oldpwd; else unset OLDPWD; fi
    return "$_rc"
}

# Canonicalize a file path (resolve symlinks). exec follows symlinks, so a
# user-owned symlink pointing at a hostile target must be judged by the TARGET.
# realpath/`readlink -f` are absent on older macOS; fall back to a `pwd -P` walk
# of the parent (the leaf's own ownership is still checked via `-O`, which
# dereferences symlinks). Prints the resolved path, or fails.
_to_realpath() {
    local p="$1" d b
    if command -v realpath >/dev/null 2>&1; then
        realpath "$p" 2>/dev/null && return 0
    fi
    if readlink -f "$p" >/dev/null 2>&1; then
        readlink -f "$p" 2>/dev/null && return 0
    fi
    d=${p%/*}
    if [ "$d" = "$p" ]; then d=.; elif [ -z "$d" ]; then d=/; fi
    b=${p##*/}
    _canonicalize_dir "$d" || return 1
    printf '%s/%s\n' "$_CANON_DIR" "$b"
}

# Print a path's permission bits as octal, ZERO-PADDED to at least 3 digits.
# GNU stat first, then BSD/macOS stat. Fails if neither works (caller refuses
# trust). The pad matters: GNU `stat -c %a` prints "2" for mode 0002, and the
# caller's last-3-digit slice would then read EMPTY group/other digits -- a set
# write bit reading as clean, a false-accept. Flooring to 3 digits makes the
# group/other-writable check robust to stat's short formatting.
_to_mode() {
    local mode
    mode=$(stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null) || return 1
    [ -n "$mode" ] || return 1
    while [ "${#mode}" -lt 3 ]; do mode="0$mode"; done
    printf '%s\n' "$mode"
}

# True IFF the interpreter (after symlink resolution) AND its containing dir are
# both owned by the effective uid and writable by NOBODY else (not group, not
# other) -- the trust boundary ssh/sudo/git(safe.directory) use. This is a pure
# stat check; it never runs the target (deciding trust by executing the binary
# would mean running attacker code to find out whether it is safe). It lets any
# version-manager shim (mise/pyenv/asdf/rbenv/custom dir, under any home root)
# be trusted generically, while a hijack `python3` in a world-writable or
# foreign-owned dir stays refused. POSIX only -- the caller gates out Windows,
# where stat ownership/mode is faked under Git-Bash/MSYS.
_to_owned_unwritable() {
    local p="$1" real dir mode g o
    real=$(_to_realpath "$p") || return 1
    [ -n "$real" ] || return 1
    dir=$(dirname "$real") || return 1
    # Ownership: `-O` == owned by the effective uid (portable, no stat parse;
    # dereferences symlinks so the resolved target's owner is what's checked).
    [ -O "$real" ] || return 1
    [ -O "$dir" ]  || return 1
    # Not group- or other-writable, on BOTH the file and its dir. The low 3
    # octal digits are user/group/other; a set write bit makes the digit 2,3,6,7.
    mode=$(_to_mode "$real") || return 1
    mode=${mode: -3}; g=${mode:1:1}; o=${mode:2:1}
    case "$g" in 2|3|6|7) return 1 ;; esac
    case "$o" in 2|3|6|7) return 1 ;; esac
    mode=$(_to_mode "$dir") || return 1
    mode=${mode: -3}; g=${mode:1:1}; o=${mode:2:1}
    case "$g" in 2|3|6|7) return 1 ;; esac
    case "$o" in 2|3|6|7) return 1 ;; esac
    return 0
}

_is_safe_prefix() {
    local IFS=$' \t\n'
    local binpath="$1" prefix
    # Reject path traversal FIRST: a '..' component lets a textual prefix match
    # (e.g. /usr/bin/../../tmp/evil/python3) pass the allow-list globs below yet
    # resolve OUTSIDE a trusted dir at exec time. Interpreter paths are absolute
    # and never legitimately contain a '..' path component.
    case "$binpath" in
        *"/../"*|*"/..") return 1 ;;
    esac
    for prefix in $_SAFE_PREFIXES; do
        case "$binpath" in
            "$prefix"/*) return 0 ;;
        esac
    done
    # Windows install locations (git-bash/MSYS path form, e.g. /c/...).
    # Drive-letter-anchored to preserve the anti-PATH-hijack intent.
    # Version-number suffixes block directory-name spoofing (e.g. Python3-evil).
    case "$binpath" in
        # +([0-9]) anchors the version suffix to digits-only so a spoofed
        # dir name like Python3-evil cannot pass (previously * crossed / and
        # matched Python3-evil/python.exe). The trailing /* requires a path
        # separator after the version component.
        /[a-zA-Z]/Program\ Files/Python[23]+([0-9])/*)                 return 0 ;;
        /[a-zA-Z]/Program\ Files\ \(x86\)/Python[23]+([0-9])/*)        return 0 ;;
        /[a-zA-Z]/Python3+([0-9])/*)                                   return 0 ;;
        /[a-zA-Z]/Users/*/AppData/Local/Programs/Python/*)              return 0 ;;
        /[a-zA-Z]/Users/*/AppData/Local/Microsoft/WindowsApps/*)        return 0 ;;
        # Version-manager shims, Windows default data dirs. Hardcoded default
        # locations only -- never derived from MISE_DATA_DIR/PYENV_ROOT, which
        # would reopen the PATH-hijack vector. POSIX shims are covered generically
        # by the ownership fallback below; Windows has no reliable stat, so its
        # managers are enumerated here. (mise pattern, trekie86.)
        /[a-zA-Z]/Users/*/AppData/Local/mise/shims/*)                   return 0 ;;
        /[a-zA-Z]/Users/*/.pyenv/pyenv-win/shims/*)                     return 0 ;;
        # Default per-user installs of conda, Scoop and uv-managed Pythons,
        # and the all-users conda dirs under ProgramData (admin-writable).
        # Same trust tier as AppData/Local/Programs/Python above: without
        # them every hook exited 0 doing nothing for these users.
        /[a-zA-Z]/Users/*/miniconda3/*|/[a-zA-Z]/Users/*/anaconda3/*)   return 0 ;;
        /[a-zA-Z]/Users/*/miniforge3/*|/[a-zA-Z]/Users/*/mambaforge/*)  return 0 ;;
        /[a-zA-Z]/ProgramData/miniconda3/*|/[a-zA-Z]/ProgramData/anaconda3/*) return 0 ;;
        /[a-zA-Z]/Users/*/scoop/apps/python+([0-9])/*)                  return 0 ;;
        /[a-zA-Z]/Users/*/scoop/apps/python/*)                          return 0 ;;
        /[a-zA-Z]/Users/*/AppData/Roaming/uv/python/*)                  return 0 ;;
        # All-users `py` launcher lives in the (admin-only-writable) Windows dir.
        # Exact filename keeps the anti-hijack intent (no wildcard in that dir).
        /[a-zA-Z]/Windows/py.exe)                                      return 0 ;;
        /[a-zA-Z]/Windows/pyw.exe)                                     return 0 ;;
    esac
    # Case-insensitive WindowsApps allow for Windows-style drive-letter
    # paths. On a case-insensitive FS the dir can be any casing; the drive-
    # letter anchor ([a-zA-Z]/) constrains this to Windows-style paths so
    # Linux is unaffected.
    case "$binpath" in
        /[a-zA-Z]/*)
            _path_contains_windowsapps "$binpath" && return 0
            ;;
    esac
    # HYBRID FALLBACK (POSIX only): the hardcoded allowlist above cannot
    # enumerate every version manager (mise/pyenv/asdf/rbenv/...), every custom
    # data dir (MISE_DATA_DIR, PYENV_ROOT), or every home root (/home/*, /root,
    # NFS). Rather than a manager-by-manager treadmill, bless an interpreter the
    # allowlist missed by an ownership/permission gate: it and its dir must be
    # owned by us and writable by nobody else (see _to_owned_unwritable). This is
    # strictly narrower than "any shim dir" -- a hijack python3 in /tmp/evil or
    # another user's tree is still refused -- and it never runs the target.
    # Skipped on Windows: Git-Bash/MSYS stat ownership+mode is unreliable, and
    # its managers are covered by the drive-letter patterns above.
    if ! _is_msys_platform; then
        _to_owned_unwritable "$binpath" && return 0
    fi
    return 1
}

# The cache is an optional optimization only. Any setup, read, or write failure
# leaves _PY_CACHE_FILE empty (or is ignored) so interpreter discovery proceeds
# exactly as it did before caching was added.
_PY_CACHE_FILE=""

# Hard ceiling on records in the interpreter-cache dir. The key already
# dedupes PATH noise (see _setup_interpreter_cache), but candidate churn can
# still accumulate records slowly (venvs created/deleted over months); cap
# with oldest-first eviction so the dir can never regrow toward the 174
# files the whole-PATH checksum produced.
_PY_CACHE_MAX_FILES=32

_is_msys_platform() {
    # Bash supplies OSTYPE on Git Bash/MSYS and Cygwin. Avoid spawning uname
    # on the Windows hot path; retain the probe for other shell environments.
    case "${OSTYPE:-}" in
        msys*|cygwin*) return 0 ;;
    esac
    local platform
    platform=$(uname -s 2>/dev/null) || return 1
    case "$platform" in
        MINGW*|MSYS*|CYGWIN*) return 0 ;;
    esac
    return 1
}

# Windows is case-insensitive, so the WindowsApps directory can appear in
# any casing (WindowsApps, windowsapps, WINDOWSAPPS, Windowsapps). The old
# explicit-variant patterns (*/WindowsApps/*|*/windowsapps/*) only covered
# two casings and would miss others, letting a Store AppExecutionAlias stub
# through unprobed or skipping a legit Store install in the safe-prefix list.
# A shell pattern avoids spawning tr on every twin selection.
_path_contains_windowsapps() {
    case "$1" in
        */[wW][iI][nN][dD][oO][wW][sS][aA][pP][pP][sS]/*) return 0 ;;
    esac
    return 1
}

# Non-cryptographic cache partition only. Every record is still validated
# against the interpreter safety policy before exec. Bash arithmetic is masked
# to 32 bits to keep filenames bounded on both 32- and 64-bit shells.
# LC_ALL=C makes indexing byte-based, independent of the user's locale.
_cache_checksum() {
    local LC_ALL=C hash=0 char byte
    # read advances linearly; indexing a long Bash string for each byte is
    # quadratic. The here-string adds the same final newline to every key.
    while IFS= read -r -n 1 -d '' char; do
        printf -v byte '%d' "'$char"
        hash=$(( (hash * 65599 + byte) & 4294967295 ))
    done <<< "$1"
    _CACHE_CHECKSUM=$hash
}

_cache_dir_is_per_user() {
    local cache_dir="$1" cache_real root
    # In-place builtin canonicalize (no subshell) -- this runs on every cache
    # HIT on MSYS, where each $(cd ...) fork is a process.
    _canonicalize_dir "$cache_dir" || return 1
    cache_real=$_CANON_DIR
    for root in "${XDG_CACHE_HOME:-}" "${HOME:-}"; do
        [ -n "$root" ] && [ -d "$root" ] || continue
        _canonicalize_dir "$root" || continue
        case "$cache_real" in
            "$_CANON_DIR"/*) return 0 ;;
        esac
    done
    return 1
}

_cache_dir_ready() {
    local cache_dir="$1"
    if [ ! -d "$cache_dir" ]; then
        (umask 077; mkdir -p "$cache_dir") >/dev/null 2>&1 || return 1
    fi
    [ -d "$cache_dir" ] && [ -w "$cache_dir" ] || return 1
    if _is_msys_platform; then
        # Git Bash/MSYS2/Cygwin emulate POSIX ownership, so `test -O` can reject
        # the current user's own directory. Canonical confinement under HOME or
        # XDG_CACHE_HOME supplies the equivalent Windows ACL trust boundary.
        _cache_dir_is_per_user "$cache_dir"
    else
        # On native POSIX, require ownership rather than mere writability so a
        # planted cache record in another user's directory is never trusted.
        [ -O "$cache_dir" ]
    fi
}

# _python_candidate_paths -> sets _CAND_PATHS to the ordered list of PATH
# entries that contain a python3 / python / py interpreter file.
#
# The cache key must change iff find_interpreter() can return a different
# answer. find_interpreter walks PATH in order and probes
# $dir/{python3,python,py}{,.exe} (+ .bat/.cmd on Windows), so its answer
# depends only on PATH entries that HOLD one of those names. Keying on the
# whole PATH string minted a new record for any PATH churn (one machine
# accumulated 174 files); keying on the candidate set dedupes every PATH that
# yields the same discovery answer while still separating PATHs whose answers
# can differ. No candidates still gets a stable key -- the direct-probe
# fallback result is equally cacheable. Bash builtins only (check exact
# names with -x and -s): this runs on every cache HIT, so no utilities and
# no subshells may be used here.
_python_candidate_paths() {
    local dir f IFS=:
    local -a names=(python3 python py python3.exe python.exe py.exe)
    _CAND_PATHS=""
    if _is_msys_platform; then
        names+=(python3.bat python3.cmd python.bat python.cmd py.bat py.cmd)
    fi
    for dir in ${PATH:-}; do
        [ -n "$dir" ] || dir="."
        # A glob scans every directory entry, even in huge bin directories.
        for f in "${names[@]}"; do
            f="$dir/$f"
            [ -x "$f" ] && [ -s "$f" ] || continue
            # Key on the dir once even when it holds several names: discovery's
            # answer is the dir ORDER, and which name wins inside a dir is
            # decided by the same executable checks repeated here.
            _CAND_PATHS="${_CAND_PATHS}${dir}"$'\n'
            break
        done
    done
}

# _prune_interpreter_cache -- oldest-first eviction keeping the record dir
# <= _PY_CACHE_MAX_FILES. Called only on the WRITE (miss) path: misses already
# pay for discovery, while the `ls`/`rm` below would be unaffordable process
# launches on the hit path this whole change set exists to cheapen.
_prune_interpreter_cache() {
    [ -n "$_PY_CACHE_FILE" ] || return 0
    local cache_dir=${_PY_CACHE_FILE%/*}
    local f i count=0
    local -a files=()
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        [ "$f" = "$_PY_CACHE_FILE" ] && continue
        files+=("$f")
        count=$((count + 1))
    done <<EOF
$(ls -1tr "$cache_dir"/interpreter-e*-*.cache 2>/dev/null)
EOF
    i=0
    while [ "$count" -ge "$_PY_CACHE_MAX_FILES" ] && [ "$i" -lt "${#files[@]}" ]; do
        # `|| :` -- an unremovable record (held by antivirus, immutable) must
        # never abort the launcher under `set -e`: that abort would land before
        # the cache write, so no new record is ever stored and every later hook
        # aborts the same way.
        rm -f -- "${files[$i]}" 2>/dev/null || :
        i=$((i + 1))
        count=$((count - 1))
    done
}

_setup_interpreter_cache() {
    local launcher_dir plugin_dir plugin_hash path_hash cache_dir hash_output

    launcher_dir=${0%/*}
    [ "$launcher_dir" != "$0" ] || launcher_dir=.
    # In-place builtin canonicalize -- the $(cd ...) form forked a bash
    # subshell on every cache HIT on MSYS.
    if ! _canonicalize_dir "$launcher_dir"; then
        return 0
    fi
    plugin_dir=$_CANON_DIR

    # The PATH half of the key covers only what can change discovery's answer
    # (the PATH entries that actually hold a python/py candidate), not the
    # whole PATH string.
    _python_candidate_paths

    if _is_msys_platform; then
        # Windows process startup is expensive. Keep both checksums in Bash.
        _cache_checksum "$plugin_dir"
        plugin_hash=$_CACHE_CHECKSUM
        _cache_checksum "$_CAND_PATHS"
        path_hash=$_CACHE_CHECKSUM
    else
        # Native POSIX utility startup is cheap; cksum avoids a shell byte
        # loop on unusually long PATHs. Failure simply disables the cache.
        hash_output=$(printf '%s' "$plugin_dir" | cksum 2>/dev/null) || return 0
        plugin_hash=${hash_output%% *}
        hash_output=$(printf '%s' "$_CAND_PATHS" | cksum 2>/dev/null) || return 0
        path_hash=${hash_output%% *}
        case "$plugin_hash" in ''|*[!0-9]*) return 0 ;; esac
        case "$path_hash" in ''|*[!0-9]*) return 0 ;; esac
    fi

    if [ "${TOKEN_OPTIMIZER_PY_CACHE+x}" = x ]; then
        cache_dir=$TOKEN_OPTIMIZER_PY_CACHE
        [ -n "$cache_dir" ] || return 0
        _cache_dir_ready "$cache_dir" || return 0
    else
        cache_dir=""
        if [ -n "${XDG_CACHE_HOME:-}" ]; then
            cache_dir="${XDG_CACHE_HOME}/token-optimizer/pylauncher"
        elif [ -n "${HOME:-}" ]; then
            cache_dir="${HOME}/.cache/token-optimizer/pylauncher"
        fi

        # No shared/world-predictable fallback (e.g. /tmp/token-optimizer-$UID):
        # such a path lets another local user pre-create the dir and plant a
        # poisoned interpreter record. If no per-user home cache dir is available
        # and writable, caching stays OFF and discovery runs exactly as before
        # (fail-open). HOME is set in every supported hook env, incl. Git Bash.
        { [ -n "$cache_dir" ] && _cache_dir_ready "$cache_dir"; } || return 0
    fi

    # Cache key includes a PROBE-LOGIC EPOCH. The key is otherwise
    # plugin-dir + PATH checksums, neither of which changes when the launcher's
    # interpreter-liveness logic changes -- so a user already bitten by a stale
    # probe has a
    # cache record naming the DEAD WindowsApps stub, and the fixed probe never runs
    # on a cache HIT (only on a miss). Bumping this epoch renames the cache file, so
    # every stale record is ignored once on upgrade: discovery re-runs, the new
    # probe rejects the dead stub, and a healthy interpreter is cached under the new
    # key. Bump `e4` on any future change to interpreter-liveness probing.
    # (e4: the PATH half of the key changed from the whole PATH string to the
    # candidate-dir set -- see _python_candidate_paths.)
    _PY_CACHE_FILE="${cache_dir%/}/interpreter-e4-${plugin_hash}-${path_hash}.cache"
}

# On Windows (Git Bash/MSYS), python.exe is a console-subsystem binary: each
# hook invocation allocates a transient console window (the "flash") and can
# orphan a conhost.exe. pythonw.exe is the GUI-subsystem twin shipped beside
# it by python.org; launching it allocates no console. We prefer pythonw.exe
# at EXEC time (not discovery time) so a stale cache record that still names
# python.exe does not keep flashing forever -- the cache key is unchanged, so
# the swap must happen on every exec, in both _exec_cached_interpreter and
# _exec_discovered_interpreter.
#
# Constraints (each is a real failure mode, not paranoia):
#   * Same directory only: pythonw.exe must sit next to the resolved
#     python.exe (same install, same version). We never synthesise a path
#     from PATH.
#   * Skip WindowsApps: a Microsoft Store pythonw AppExecutionAlias exits
#     silently outside an interactive token (see measure.py).
#   * stdout must be a pipe, not a tty: pythonw is GUI-subsystem. When its
#     std handles are not valid pipes, CPython sets sys.stdout/sys.stderr to
#     None and the hook protocol goes dark while the process exits 0 -- the
#     top regression for this change. A tty on fd 1 means a console is
#     already attached (no flash to avoid) AND pythonw could null it, so we
#     keep python.exe there. The hook context always provides a pipe, which
#     pythonw inherits intact.
#   * Non-Windows is a strict no-op: the MSYS guard short-circuits before any
#     filesystem probe, so POSIX behaviour is byte-for-byte unchanged.
#   * py.exe (the `py -3` launcher) swaps to pyw.exe in the same directory.
#     pyw.exe is the GUI-subsystem launcher twin and `pyw -3` execs
#     pythonw.exe. Every other guard (same-dir, safe prefix, WindowsApps
#     skip, tty check, liveness probe) applies to pyw.exe unchanged.
#
# Sets _PYW_INTERP to the chosen interpreter (pythonw.exe when swapped, else
# the input unchanged). Selection never fails -- on any doubt we keep the
# caller's interpreter, so this can only ever opt INTO pythonw, never block
# an exec. Uses a variable (not stdout) so the [ -t 1 ] guard sees the
# launcher's real fd 1, not a command-substitution pipe.
_maybe_swap_to_pythonw() {
    local interp="$1" dir twin pythonw
    _PYW_INTERP="$interp"
    case "$interp" in
        */python|*/python3|*/python.exe|*/python3.exe) twin="pythonw.exe" ;;
        */py|*/py.exe) twin="pyw.exe" ;;
        *) return 0 ;;
    esac
    _is_msys_platform || return 0
    if [ -t 1 ]; then
        return 0
    fi
    dir=${interp%/*}
    pythonw="${dir}/${twin}"
    [ -f "$pythonw" ] && [ -x "$pythonw" ] && [ -s "$pythonw" ] || return 0
    _is_safe_prefix "$pythonw" || return 0
    # Case-insensitive WindowsApps skip (any casing on case-insensitive FS).
    _path_contains_windowsapps "$pythonw" && return 0
    # Liveness-probe the twin before committing to it. A corrupt/garbage
    # pythonw.exe (e.g. a half-overwritten install twin, or a 0xC000-style
    # Windows stub) passes the -f/-x/-s metadata checks but exits nonzero
    # (often 127) when actually run. exec consumes the process, so a dead
    # twin would brick every hook exec and the launcher's fallback ladder
    # becomes unreachable. Probe exactly like find_interpreter probes
    # WindowsApps python.exe: 2s timeout, -c "" (no program), stdin from
    # /dev/null so the hook's real stdin is never consumed by the probe.
    # On any doubt, keep python.exe (return 0) -- this can only ever opt
    # INTO pythonw, never block an exec.
    # --kill-after=1s escalates to SIGKILL 1s after SIGTERM. pythonw is
    # GUI-subsystem and can ignore SIGTERM (no console handler), leaving a
    # hung twin holding the 2s budget past expiry and stalling the hook.
    if command -v timeout >/dev/null 2>&1; then
        timeout --kill-after=1s 2s "$pythonw" -c "" </dev/null >/dev/null 2>&1 || return 0
    else
        "$pythonw" -c "" </dev/null >/dev/null 2>&1 || return 0
    fi
    _PYW_INTERP="$pythonw"
}

_exec_cached_interpreter() {
    local record payload interp marker

    [ -n "$_PY_CACHE_FILE" ] && [ -f "$_PY_CACHE_FILE" ] || return 1
    record=""
    if ! IFS= read -r record 2>/dev/null < "$_PY_CACHE_FILE"; then
        return 1
    fi
    case "$record" in
        $'INTERP\t'*) payload=${record#*$'\t'} ;;
        *) return 1 ;;
    esac
    case "$payload" in
        *$'\t'*)
            interp=${payload%%$'\t'*}
            marker=${payload#*$'\t'}
            [ "$marker" = "-3" ] || return 1
            ;;
        *)
            interp=$payload
            marker=""
            ;;
    esac
    [ -n "$interp" ] || return 1
    case "$interp" in
        /*) ;;
        *) return 1 ;;
    esac
    # A cache record must name the discovered interpreter (python.exe/py.exe),
    # never its GUI twin (the swap is exec-only, see _maybe_swap_to_pythonw).
    # A record ending in /pythonw.exe or /pyw.exe is either poisoned or a stale
    # artefact of a broken twin that should have been probed out -- reject and
    # let discovery re-run, rather than exec'ing a possibly-dead twin directly.
    case "$interp" in
        */pythonw.exe|*/pyw.exe) return 1 ;;
    esac
    [ -x "$interp" ] && [ -s "$interp" ] || return 1
    # A cache entry never bypasses the anti-PATH-hijack policy.
    _is_safe_prefix "$interp" || return 1
    # Windows: prefer the GUI-subsystem pythonw.exe twin at exec time so a
    # cached python.exe record does not keep flashing. No-op off-Windows.
    _maybe_swap_to_pythonw "$interp"
    interp=$_PYW_INTERP
    [ -n "$interp" ] || return 1
    [ -x "$interp" ] && [ -s "$interp" ] || return 1
    _is_safe_prefix "$interp" || return 1

    if [ "$marker" = "-3" ]; then
        _try_exec "$interp" -3 "$@"
        return 1
    fi
    if ! _is_msys_platform && [ "${1-}" != "" ]; then
        case "${1-}" in
            */hooks/run.py)
                if [ -z "${PYTHONPATH:-}" ] && [ -z "${PYTHONSTARTUP:-}" ]; then
                    _try_exec "$interp" -S -I -X utf8 "$@"
                    return 1
                fi
                _try_exec "$interp" -X utf8 "$@"
                return 1 ;;
        esac
    fi
    _try_exec "$interp" "$@"
}

_write_interpreter_cache() {
    local interp="$1" marker="$2" cache_tmp

    [ -n "$_PY_CACHE_FILE" ] || return 0
    _prune_interpreter_cache
    cache_tmp="${_PY_CACHE_FILE}.tmp.$$"
    if [ "$marker" = "-3" ]; then
        (umask 077; set -C; printf 'INTERP\t%s\t-3\n' "$interp" > "$cache_tmp" &&
            mv -f "$cache_tmp" "$_PY_CACHE_FILE") 2>/dev/null || :
    else
        (umask 077; set -C; printf 'INTERP\t%s\n' "$interp" > "$cache_tmp" &&
            mv -f "$cache_tmp" "$_PY_CACHE_FILE") 2>/dev/null || :
    fi
    return 0
}

_exec_discovered_interpreter() {
    local interp="$1" marker="$2"
    shift 2

    # Discovery already applied the safe-prefix check. Re-applying it here
    # makes that invariant explicit at the shared cache-write/exec boundary.
    _is_safe_prefix "$interp" || return 1
    _write_interpreter_cache "$interp" "$marker"
    # Windows: prefer the GUI-subsystem pythonw.exe twin at exec time. The
    # cache record keeps naming python.exe (the discovered interpreter), and
    # the swap is reapplied on every exec -- including cache hits -- so a
    # stale record never freezes us on the flashing python.exe. No-op
    # off-Windows.
    _maybe_swap_to_pythonw "$interp"
    interp=$_PYW_INTERP
    [ -n "$interp" ] || return 1
    [ -x "$interp" ] && [ -s "$interp" ] || return 1
    _is_safe_prefix "$interp" || return 1
    if [ "$marker" = "-3" ]; then
        _try_exec "$interp" -3 "$@"
        return 1
    fi
    if ! _is_msys_platform && [ "${1-}" != "" ]; then
        case "${1-}" in
            */hooks/run.py)
                if [ -z "${PYTHONPATH:-}" ] && [ -z "${PYTHONSTARTUP:-}" ]; then
                    _try_exec "$interp" -S -I -X utf8 "$@"
                    return 1
                fi
                _try_exec "$interp" -X utf8 "$@"
                return 1 ;;
        esac
    fi
    _try_exec "$interp" "$@"
}

# Explicit user override (see above for the common POSIX fast path).
# pyenv / asdf / conda / venv interpreters, and Codex Desktop's bundled runtime,
# live outside the PATH-hijack safe-prefix allow-list and are otherwise rejected.
# Naming one in TOKEN_OPTIMIZER_PYTHON is an explicit trust decision by the user,
# so it bypasses the allow-list, but we still verify it is genuinely a Python 3
# before exec so a stale/broken/wrong override degrades instead of wedging.
if [ -n "${TOKEN_OPTIMIZER_PYTHON:-}" ]; then
    _ov="$TOKEN_OPTIMIZER_PYTHON"
    if [ -x "$_ov" ] && [ -s "$_ov" ] && \
       "$_ov" -c 'import sys; sys.exit(0 if sys.version_info[0] >= 3 else 1)' >/dev/null 2>&1; then
        _try_exec "$_ov" "$@" || :
    fi
    echo "token-optimizer: TOKEN_OPTIMIZER_PYTHON=$_ov is not a working Python 3; ignoring it" >&2 || :
fi

_setup_interpreter_cache
_exec_cached_interpreter "$@" || :

# Decide whether a WindowsApps candidate is a real Store install
# or a dead AppExecutionAlias stub -- WITHOUT flashing a console window on
# the common path. The old probe ran the console-subsystem `python.exe
# --version` on every cache miss, which is exactly the flash this launcher
# exists to prevent.
#
# Design (revised for the WindowsApps probe fix): the CANDIDATE ITSELF must supply POSITIVE PROOF
# OF LIFE by writing a marker to a temp file whose content we then require. A
# dead AppExecutionAlias stub exits without writing it. We do NOT trust a bare
# exit code (a dead alias can exit 0 silently, see measure.py), and we do NOT
# trust a sibling "twin" (pythonw.exe): the WindowsApps probe proved that in WindowsApps each
# alias name is claimed independently, so a LIVE pythonw twin can sit beside a
# DEAD python3.exe from a different package -- the old twin probe then cached
# and exec'd the dead stub on every hook. Only the candidate's own liveness
# decides now.
#
# Flash tradeoff (the no-flash concern): the twin was GUI-subsystem, so probing
# it never flashed a console; probing the console candidate directly can flash
# a window ONCE on a cache miss. That regression is accepted deliberately -- a
# silently-dead cached interpreter breaks EVERY hook for affected users, which
# is far worse than a one-time flash that only occurs on the rare cache-miss
# path (the result is cached immediately after). The old code already ran the
# console candidate directly in its `--version` fallback, so invoking the
# candidate here is not a new class of behavior.
#
# Two-tier ladder (both key on the CANDIDATE, never a twin):
#   Tier 1 -- write-marker: candidate writes "ok" via -c -> alive (fast positive).
#   Tier 2 -- --version OUTPUT (not exit code): a live interpreter prints
#     "Python X.Y.Z"; a dead redirector exits 0 but prints a localized "not found /
#     install from Store" message with no version number. Matching the version
#     STRING is what makes this safe -- trusting the bare exit code was the original
#     false-pass. Tier 2 both (a) rescues a live interpreter that could not write the
#     marker (AV-blocked or unwritable temp, cold start, cygpath path mismatch) and
#     (b) rejects a dead stub that reached here because Tier 1 could not run. There
#     is no remaining exit-code-only fallback, so no surviving Store-stub false-pass.
#
# The temp path is handed to the candidate as a native Windows path via cygpath
# when available, so the probe is immune to MSYS argv path-conversion settings
# (MSYS_NO_PATHCONV). Probe stdin comes from /dev/null so the hook's real stdin
# is never consumed. C6 timeout semantics (2s budget, SIGKILL escalation 1s
# after SIGTERM) apply to the probe and the fallback. Strict POSIX no-op is
# preserved: this function is only reached for paths matching
# _path_contains_windowsapps, exactly like the old inline probe.
_probe_windowsapps_candidate() {
    local binpath="$1" probe_tmp probe_arg out ver
    # Probe the CANDIDATE ITSELF, never a sibling "twin". In WindowsApps each
    # App Execution Alias name is claimed independently, so pythonw.exe can resolve
    # to a DIFFERENT, live package (e.g. the Python Install Manager) while this
    # candidate (python3.exe) is a dead Microsoft Store redirector. The old code
    # proof-of-life-probed the twin, so a live twin masked a dead candidate and the
    # dead stub got cached and exec'd on every hook. Only the candidate's own
    # liveness may decide.
    #
    # Safe-prefix and a working `timeout` gate the WHOLE function, so both tiers sit
    # under the same guards: never exec an untrusted path, and never run the
    # candidate UNBOUNDED (a blocking/half-broken stub would otherwise hang every
    # hook forever). Without `timeout` we fail closed -- return 1 so discovery
    # advances to the next candidate -- rather than risk an unbounded spawn.
    _is_safe_prefix "$binpath" || return 1
    command -v timeout >/dev/null 2>&1 || return 1
    # Tier 1 (fast positive): the candidate writes a proof-of-life marker via -c. A
    # live interpreter writes "ok"; a dead redirector ignores -c and writes nothing.
    # mktemp already creates a fresh empty 0600 file, so no pre-truncation is needed.
    probe_tmp=$(mktemp "${TMPDIR:-/tmp}/token-optimizer-pyprobe.XXXXXX" 2>/dev/null) || probe_tmp=""
    if [ -n "$probe_tmp" ]; then
        probe_arg=$(cygpath -w "$probe_tmp" 2>/dev/null) || probe_arg=""
        [ -n "$probe_arg" ] || probe_arg="$probe_tmp"
        timeout --kill-after=1s 2s "$binpath" -c \
            'import sys; open(sys.argv[1], "w").write("ok")' \
            "$probe_arg" </dev/null >/dev/null 2>&1 || :
        out=$(cat "$probe_tmp" 2>/dev/null) || out=""
        rm -f "$probe_tmp" 2>/dev/null || :
        if [ "$out" = "ok" ]; then
            return 0   # definitive: the candidate itself is a live interpreter
        fi
    fi
    # Tier 2 (discriminating fallback): trust the candidate's --version OUTPUT, never
    # its exit code. A dead Store redirector exits 0 (the old false pass) but prints a
    # "not found / install from Store" banner; a live interpreter LEADS with
    # "Python X.Y.Z". Matching the version string -- not the exit code -- closes BOTH
    # failure modes the marker probe alone left open:
    #   * a LIVE interpreter that merely could not write the marker (AV/DLP-blocked
    #     temp, cold start over budget, cygpath path mismatch, no writable temp) is
    #     still accepted here instead of being wrongly rejected; and
    #   * a DEAD stub reached because Tier 1 could not run (no writable temp) is
    #     rejected here instead of false-passing on a bare exit-0.
    # Discriminator is hardened against a LOCALIZED banner that names a version to
    # install (e.g. "Python 3 was not found; install from the Microsoft Store"):
    # reject the banner tokens FIRST, then require the version to LEAD the output
    # (head-anchored, no leading '*'), so a version buried in a sentence cannot pass.
    # 2>&1 because CPython has historically printed --version to stderr.
    ver=$(timeout --kill-after=1s 2s "$binpath" --version </dev/null 2>&1) || :
    case "$ver" in
        *[Nn]ot' '[Ff]ound*|*[Ii]nstall*|*[Ss]tore*|*Microsoft*) return 1 ;;
        [Pp]ython' '[0-9]*) return 0 ;;   # version string LEADS the output
        *) return 1 ;;
    esac
}

find_interpreter() {
    local name="$1"
    local IFS=:
    local dir binpath ext win_exts=""
    # pyenv-win (and some scoop shims) ship `.bat`/`.cmd` wrappers with no bare
    # or `.exe` twin on PATH, so they were never even discovered. MSYS can exec a
    # .bat directly; a mis-exec is fail-safe here (falls through to the next
    # candidate, then to the exit-0 no-block guarantee), never a wedge. Gated to
    # Windows so a POSIX box never probes for a python3.bat. NOTE: the .bat exec
    # path is only verifiable on a real Windows host -- discovery is
    # what this adds; exec is MSYS-native and may flash a console window.
    _is_msys_platform 2>/dev/null && win_exts=".bat .cmd"
    for dir in $PATH; do
        [ -n "$dir" ] || dir="."
        for ext in "" ".exe" $win_exts; do
            binpath="${dir}/${name}${ext}"
            [ -x "$binpath" ] || continue
            [ -s "$binpath" ] || continue
            # Reject interpreters outside known-safe prefix directories.
            # Prevents PATH-order attacks where a malicious dir appears first.
            _is_safe_prefix "$binpath" || continue
            # Case-insensitive WindowsApps detection (any casing on
            # case-insensitive FS). WindowsApps may contain real Store-installed
            # Python OR non-functional AppExecutionAlias stubs (non-zero-byte,
            # pass -s). Distinguish them flash-free via the GUI
            # twin's proof-of-life probe, with the console --version probe as
            # the fallback authority -- see _probe_windowsapps_candidate.
            if _path_contains_windowsapps "$binpath"; then
                _probe_windowsapps_candidate "$binpath" || continue
            fi
            printf "%s\n" "$binpath"
            return 0
        done
    done
    return 1
}

if py3=$(find_interpreter "python3"); then
    _exec_discovered_interpreter "$py3" "" "$@" || :
fi

if py=$(find_interpreter "python"); then
    _exec_discovered_interpreter "$py" "" "$@" || :
fi

if pyl=$(find_interpreter "py"); then
    _exec_discovered_interpreter "$pyl" "-3" "$@" || :
fi

# Direct probe: hook environments often have a stripped PATH that excludes
# the user's Python. Check known locations directly as a fallback.
for _direct in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3 \
               /home/linuxbrew/.linuxbrew/bin/python3; do
    if [ -x "$_direct" ] && [ -s "$_direct" ] && _is_safe_prefix "$_direct"; then
        _exec_discovered_interpreter "$_direct" "" "$@" || :
    fi
done

# HOOK-SAFETY: we are now on the terminal degradation path and WILL `exit 0`.
# Disable `set -e` first so NOTHING below can abort non-zero before that exit --
# in particular a diagnostic `echo >&2` when the harness invoked the hook with
# stderr closed: under `set -e` the failed write aborts with a non-zero status,
# which is a blocking hook. `set +e` makes the whole exit path unconditional.
set +e
echo "token-optimizer: no usable Python 3 interpreter found" >&2
echo "  tried: python3, python, py -3, direct paths, TOKEN_OPTIMIZER_PYTHON" >&2
echo "  fix: set TOKEN_OPTIMIZER_PYTHON=/path/to/python3 (pyenv/asdf/conda/venv are fine)," >&2
echo "       or install Python 3 from https://python.org/ , then restart your agent" >&2
# HOOK-SAFETY (never remove): this launcher is invoked ONLY from hook wrappers in
# hooks/hooks.json. A hook MUST NOT exit non-zero. Codex and Claude Code treat a
# non-zero PreToolUse hook as a tool-blocking failure, so a missing interpreter
# here would fail on EVERY Read and Bash and freeze the session ("shell runner
# unavailable"). The `; exit 0` in the wrapper is dead code once `exec` replaces
# the shell, so the guarantee has to live here. Degrade cleanly instead: skip the
# optimization and let the tool proceed. Diagnostics above went to stderr.
exit 0
# end of python-launcher
