#!/usr/bin/env python3
"""Reversible arrival-time shrink for top carried tool-result classes (PostToolUse).

Targets the two highest-headroom carried Bash tool-result classes identified by
the carry oracle:
  1. ``carry_file_read_shrink``: unchanged-region block elision for Bash file
     reads (``sed -n``, ``nl``, ``cat``, ``head``, ``tail``, ``bat`` and safe
     pipelines thereof) when the SAME file was already shown earlier in the same
     ``(session_id, agent_id, compaction_epoch)``. First reads pass through
     verbatim; changed/new lines stay verbatim with 2 lines of context; only
     contiguous unchanged blocks (>= 6 lines, >= 160 chars) are collapsed with
     exact line ranges and a protected ``expand <key>`` recovery pointer.
  2. ``carry_search_shrink``: lossless path-prefix factoring + session
     duplicate-match elision + compound/wrapped search bounding for Bash search
     outputs (``grep``/``rg``/``git grep``/compound wrappers) not already
     compressed by ``bash_compress``. Preserves every strict-critical hit and
     every diagnostic/error line verbatim, archives full raw output via
     ``archive_retention.write_protected_entry``, and attaches ``expand <key>``.

Safety & performance invariants:
  - Pure stdlib, Python 3.9+, < 2 ms cold import.
  - Only SHA-1/SHA-256 digests are persisted in the bounded per-session carry
    index (never raw content, never raw paths, 0o600 permissions, atomic write).
  - Compaction-epoch aware: index resets automatically whenever the session
    transcript advances past a compaction boundary.
  - Fail-open everywhere: any parse ambiguity, archive failure, or safety-gate
    rejection returns ``None`` so the raw output stands untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import tempfile
from pathlib import Path
from typing import Any, Optional

from shown_lines import context_transcript

FEATURE_FILE_READ = "carry_file_read_shrink"
FEATURE_SEARCH = "carry_search_shrink"

# Size & savings thresholds (MIN_SAVINGS_TOKENS exceeds recovery-turn allowance).
MIN_FILE_READ_CHARS = 1200
MIN_FILE_READ_LINES = 20
MIN_SEARCH_CHARS = 1000
MIN_SEARCH_LINES = 10
MIN_SAVINGS_RATIO = 0.10
MIN_SAVINGS_TOKENS = 320

# File-read unchanged-block matching parameters.
WINDOW_LINES = 6
MIN_ELIDE_LINES = 6
MIN_ELIDE_CHARS = 160
CONTEXT_RADIUS = 2
ANCHOR_LINES = 3

# Search shrink parameters.
MIN_DUP_MATCH_RUN = 4
COMPOUND_MAX_PER_FILE = 5
COMPOUND_MAX_FILES = 25

# Bounded per-session index caps (keeps disk I/O < 2 ms even in long sessions).
_MAX_TRACKED_FILES = 48
_MAX_WINDOWS_PER_FILE = 1024
_MAX_SEARCH_HASHES = 2048
_MAX_CTX_HASHES = 4096
_INDEX_VERSION = 1

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_NUM_ARROW_RE = re.compile(r"^\s*(\d+)(?:\u2192|\t)(.*)$")
_NUM_SPACE_RE = re.compile(r"^\s*(\d+)\s{2,}(.*)$")
_SEARCH_HIT_RE = re.compile(r"^((?:[A-Za-z]:)?[^:\r\n]+):(\d+):(.*)$")
_SEARCH_CTX_RE = re.compile(r"^((?:[A-Za-z]:)?[^:\r\n]+\.[A-Za-z0-9]{1,10})-(\d+)-(.*)$")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_COMPOUND_KEYWORDS = frozenset({
    "for", "while", "until", "if", "then", "else", "elif", "fi",
    "do", "done", "case", "esac", "function", "select", "{", "}", "[[", "]]",
})

_FILE_READ_PRODUCERS = frozenset({"sed", "gsed", "cat", "nl", "head", "tail", "bat"})
_FILE_READ_FILTERS = frozenset({"nl", "sed", "gsed", "head", "tail", "cat"})
_SEARCH_CMDS = frozenset({"grep", "ggrep", "egrep", "fgrep", "rg", "ag", "ack"})
_FLAGS_WITH_ARG: dict[str, frozenset[str]] = {
    "sed": frozenset({"-e", "-f"}),
    "gsed": frozenset({"-e", "-f"}),
    "nl": frozenset({"-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w"}),
    "head": frozenset({"-n", "-c"}),
    "tail": frozenset({"-n", "-c"}),
    "bat": frozenset({"-r", "--line-range", "-l", "--language", "--style", "--theme"}),
    "cat": frozenset(),
}
_SAFE_SINK_REDIRS = frozenset({"/dev/null", "/dev/stderr", "/dev/stdout", "/dev/fd/1", "/dev/fd/2"})


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


def _est_tokens(text: str) -> int:
    if not text:
        return 0
    try:
        from token_estimate import estimate_host_billed_tokens
        return int(estimate_host_billed_tokens(text))
    except Exception:
        return max(1, len(text.encode("utf-8", errors="replace")) // 4)


def _sha1_16(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _sha256_16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _window_hash(lines: list[str]) -> str:
    return _sha1_16("\n".join(lines))


def _is_binary_like(text: str) -> bool:
    if "\x00" in text:
        return True
    sample = text[:4096]
    if not sample:
        return False
    ctrl = sum(1 for ch in sample if ord(ch) < 32 and ch not in ("\t", "\n", "\r"))
    return (ctrl / len(sample)) > 0.10


def _snapshot_dir() -> Path:
    env = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    if env:
        return Path(env)
    try:
        from plugin_env import resolve_snapshot_dir
        return resolve_snapshot_dir()
    except Exception:
        return Path.home() / ".claude" / "token-optimizer"


def _safe_store_name(store_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", (store_id or "unknown").strip())[:96]
    if not cleaned or cleaned in (".", ".."):
        return _sha256_16(store_id or "unknown")
    return cleaned


def _index_path(store_id: str) -> Path:
    return _snapshot_dir() / "carry-index" / f"{_safe_store_name(store_id)}.json"


def _compaction_epoch(transcript_path: str, prev_state: dict[str, Any]) -> str:
    from shown_lines import compaction_epoch
    return compaction_epoch(transcript_path, prev_state)


def _load_index(store_id: str, transcript_path: str = "", call_id: str = "") -> dict[str, Any]:
    path = _index_path(store_id)
    state: dict[str, Any] = {"v": _INDEX_VERSION, "gen": 0, "epoch": "", "files": {}, "search": [], "ctx": []}
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 512_000:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("v") == _INDEX_VERSION:
                state = raw
    except Exception:
        pass
    epoch = _compaction_epoch(transcript_path, state)
    from read_evidence import rewound
    # Two installs can fire on one call: the lines the other one recorded are this very output.
    twin = bool(call_id) and state.get("call") == call_id and call_id not in _own_calls
    if (twin or (transcript_path and not epoch) or (epoch and state.get("epoch") and state.get("epoch") != epoch)
            or rewound(transcript_path, state.get("call"))):
        # Compaction or /rewind occurred, or cannot be ruled out: prior lines may have left the context.
        state["files"] = {}
        state["search"] = []
        state["ctx"] = []
    if epoch:
        state["epoch"] = epoch
    if not isinstance(state.get("files"), dict):
        state["files"] = {}
    if not isinstance(state.get("search"), list):
        state["search"] = []
    if not isinstance(state.get("ctx"), list):
        state["ctx"] = []
    if not isinstance(state.get("gen"), int):
        state["gen"] = 0
    state["twin"] = twin
    if call_id or transcript_path:
        state["call"] = call_id
    return state


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        dfd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _save_index(store_id: str, state: dict[str, Any]) -> None:
    path = _index_path(store_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(str(path.parent), 0o700)
        except OSError:
            pass
        # Enforce strict bounds and monotonic generation before serializing.
        state["gen"] = int(state.get("gen", 0) or 0) + 1
        files = state.get("files", {})
        if len(files) > _MAX_TRACKED_FILES:
            for k in list(files.keys())[: len(files) - _MAX_TRACKED_FILES]:
                del files[k]
        for fk, arr in list(files.items()):
            if isinstance(arr, list) and len(arr) > _MAX_WINDOWS_PER_FILE:
                files[fk] = arr[-_MAX_WINDOWS_PER_FILE:]
        srch = state.get("search", [])
        if isinstance(srch, list) and len(srch) > _MAX_SEARCH_HASHES:
            state["search"] = srch[-_MAX_SEARCH_HASHES:]
        ctx = state.get("ctx", [])
        if isinstance(ctx, list) and len(ctx) > _MAX_CTX_HASHES:
            state["ctx"] = ctx[-_MAX_CTX_HASHES:]

        payload = json.dumps(state, separators=(",", ":"))
        fd, tmp = tempfile.mkstemp(prefix=".carry-", suffix=".tmp", dir=str(path.parent))
        try:
            if hasattr(os, "fchmod"):  # not on Windows before Python 3.13
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, str(path))
            _fsync_dir(path.parent)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Class 1: Bash file_read target extraction and unchanged-region shrink
# ---------------------------------------------------------------------------


# What the last _remember() replaced, per store: a later shrinker in the same
# call may still cut the output that was recorded as shown.
_replaced: dict[str, dict[str, Any]] = {}
_own_calls: set[str] = set()  # Calls this process recorded itself.


def _remember(store_id: str, state: dict[str, Any], raw: str, *, file_id: str = "",
              windows: Optional[list[str]] = None, search: Optional[list[str]] = None) -> None:
    """Record lines of ``raw`` as shown, unless the host only shows part of it."""
    from shown_lines import shown_whole
    if state.get("twin") or not shown_whole(raw):
        return
    _own_calls.add(str(state.get("call") or ""))
    before: dict[str, Any] = {"ctx": state["ctx"], "search": state["search"]}
    if file_id:
        before["file"] = (file_id, state["files"].get(file_id))
        prev = state["files"].get(file_id) or []
        state["files"][file_id] = list(dict.fromkeys(prev + (windows or [])))[-_MAX_WINDOWS_PER_FILE:]
    if windows:
        state["ctx"] = list(dict.fromkeys(state["ctx"] + windows))[-_MAX_CTX_HASHES:]
    if search:
        state["search"] = list(dict.fromkeys(state["search"] + search))[-_MAX_SEARCH_HASHES:]
    _save_index(store_id, state)
    _replaced[store_id] = before


def forget_last(store_id: str) -> None:
    """Undo this call's record: the output was cut after all."""
    before = _replaced.pop(store_id, None)
    if before is None:
        return
    state = _load_index(store_id)
    state["ctx"], state["search"] = before["ctx"], before["search"]
    file_id, windows = before.get("file") or ("", None)
    if file_id and windows is None:
        state["files"].pop(file_id, None)
    elif file_id:
        state["files"][file_id] = windows
    _save_index(store_id, state)


def _split_stages(command: str) -> list[tuple[str, list[str]]] | None:
    if not command:
        return None
    if any(tok in command for tok in ("$(", "`", "<<", "<(", ">(")):
        return None
    normalized = command.replace("\r\n", "\n").replace("\r", "\n")
    stages: list[tuple[str, list[str]]] = []
    for raw_line in normalized.split("\n"):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars="|&;")
            lex.whitespace_split = True
            lex.commenters = "#"
            tokens = list(lex)
        except ValueError:
            return None
        if any(t in _COMPOUND_KEYWORDS for t in tokens):
            return None
        cur: list[str] = []
        sep = ";" if stages else ""
        for tok in tokens:
            if tok in ("&&", "||", ";", "|", "|&"):
                if cur:
                    stages.append((sep, cur))
                    cur = []
                sep = tok
                continue
            cur.append(tok)
        if cur:
            stages.append((sep, cur))
    return stages or None


def _strip_stage_wrappers(tokens: list[str]) -> list[str] | None:
    """Strip env/VAR=val prefix and safe stderr/null redirects; reject file writes."""
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in ("env", "command") or _ASSIGN_RE.match(t):
            i += 1
            continue
        break
    out: list[str] = []
    while i < len(tokens):
        t = tokens[i]
        if t in ("2>&1", ">&2", "2>/dev/null"):
            i += 1
            continue
        if t == "2>" and i + 2 < len(tokens) and tokens[i + 1] == "&" and tokens[i + 2] == "1":
            i += 3
            continue
        if t == ">" and i + 2 < len(tokens) and tokens[i + 1] == "&" and tokens[i + 2] == "2":
            i += 3
            continue
        if t in ("2>", "2>>"):
            if i + 1 >= len(tokens) or tokens[i + 1] not in _SAFE_SINK_REDIRS:
                return None
            i += 2
            continue
        if t.startswith((">", "1>", "&>", "<")) or t in (">", ">>", "<"):
            return None
        out.append(t)
        i += 1
    return out


def _extract_single_read_file(stage: list[str]) -> Optional[str]:
    """Return the single target file path from a read command stage, else None."""
    if not stage:
        return None
    cmd = stage[0].rsplit("/", 1)[-1].lower()
    if cmd not in _FILE_READ_PRODUCERS:
        return None
    flags_arg = _FLAGS_WITH_ARG.get(cmd, frozenset())
    args = stage[1:]
    if cmd in ("sed", "gsed"):
        # Reject in-place edits (-i, --in-place).
        for a in args:
            if a == "--in-place" or a.startswith(("--in-place=", "-i")):
                return None
    positionals: list[str] = []
    has_explicit_script = False
    i = 0
    end_flags = False
    while i < len(args):
        a = args[i]
        if not end_flags and a == "--":
            end_flags = True
            i += 1
            continue
        if not end_flags and a.startswith("-") and a != "-":
            if a in flags_arg:
                if cmd in ("sed", "gsed") and a in ("-e", "-f"):
                    has_explicit_script = True
                i += 2
                continue
            # Combined short flags like -n10, -e'1,20p'
            if cmd in ("sed", "gsed") and a.startswith(("-e", "-f")) and len(a) > 2:
                has_explicit_script = True
            i += 1
            continue
        positionals.append(a)
        i += 1
    if cmd in ("sed", "gsed") and not has_explicit_script:
        if len(positionals) < 2:
            return None
        positionals = positionals[1:]
    if len(positionals) != 1:
        return None
    target = positionals[0]
    if not target or target == "-" or any(ch in target for ch in ("*", "?", "[")):
        return None
    return target


def extract_file_read_target(command: str, cwd: str = "") -> Optional[tuple[str, str]]:
    """Return ``(normalized_full_path, basename)`` for a single-file Bash read, else None."""
    found = _file_read(command, cwd)
    return found[:2] if found else None


def _file_read(command: str, cwd: str = "") -> Optional[tuple[str, str, list[list[str]]]]:
    """``(full_path, basename, pipeline stages)`` for a single-file Bash read, else None."""
    stages = _split_stages(command)
    if not stages:
        return None
    cur_cwd = (cwd or "").replace("\\", "/")
    idx = 0
    # Consume leading harmless cd/export/set/assignment prefixes.
    while idx < len(stages) - 1:
        sep_next = stages[idx + 1][0]
        if sep_next not in ("&&", ";"):
            break
        cleaned = _strip_stage_wrappers(stages[idx][1])
        if cleaned is None:
            return None
        if not cleaned:
            idx += 1
            continue
        head = cleaned[0]
        if head == "cd" and len(cleaned) == 2 and cleaned[1] != "-":
            d = cleaned[1].replace("\\", "/")
            cur_cwd = posixpath.normpath(d if d.startswith("/") else posixpath.join(cur_cwd, d))
            idx += 1
            continue
        if head == "export" and len(cleaned) >= 2 and all(_ASSIGN_RE.match(t) for t in cleaned[1:]):
            idx += 1
            continue
        if head == "set" and len(cleaned) >= 2:
            idx += 1
            continue
        break

    rem = stages[idx:]
    # Strip trailing harmless `|| true` or `|| :` guard.
    if len(rem) >= 2 and rem[-1][0] == "||":
        tail_clean = _strip_stage_wrappers(rem[-1][1])
        if tail_clean in (["true"], [":"]):
            rem = rem[:-1]
    if not rem:
        return None
    # Remaining stages must form a single pipeline (only '|' or '|&').
    for k in range(1, len(rem)):
        if rem[k][0] not in ("|", "|&"):
            return None

    first = _strip_stage_wrappers(rem[0][1])
    if not first:
        return None
    target = _extract_single_read_file(first)
    if not target:
        return None
    argvs = [first]
    # Any trailing pipeline stages must be pure line-preserving read filters (nl, sed, head, tail, cat).
    for k in range(1, len(rem)):
        st = _strip_stage_wrappers(rem[k][1])
        if not st:
            return None
        fcmd = st[0].rsplit("/", 1)[-1].lower()
        if fcmd not in _FILE_READ_FILTERS:
            return None
        argvs.append(st)

    t_norm = target.replace("\\", "/")
    if not t_norm.startswith("/") and cur_cwd:
        t_norm = posixpath.join(cur_cwd, t_norm)
    t_norm = posixpath.normpath(t_norm)
    base = posixpath.basename(t_norm) or "file"
    return t_norm, base, argvs


def _parse_gutter_line(line: str) -> tuple[Optional[int], str]:
    m = _NUM_ARROW_RE.match(line)
    if m:
        return int(m.group(1)), m.group(2)
    m2 = _NUM_SPACE_RE.match(line)
    if m2:
        return int(m2.group(1)), m2.group(2)
    return None, line


def shrink_file_read_output(
    command: str,
    stdout: str,
    *,
    store_id: str,
    cwd: str = "",
    transcript_path: str = "",
    call_id: str = "",
) -> Optional[str]:
    """Reversibly shrink unchanged regions of a Bash file read already shown in context.

    Returns the compact preview (without archive pointer) when net savings pass
    the gate, or ``None`` for first reads / insufficient savings.
    """
    if not stdout or len(stdout) < MIN_FILE_READ_CHARS or _is_binary_like(stdout):
        return None
    target_info = _file_read(command, cwd)
    if target_info is None:
        return None
    full_path, basename, stages = target_info
    cleaned = _strip_ansi(stdout)
    lines = cleaned.splitlines()
    n = len(lines)
    if n < MIN_FILE_READ_LINES:
        return None

    from shown_lines import file_line_of_output, numbers_lines
    numbered = numbers_lines(stages)
    parsed = [_parse_gutter_line(ln) if numbered else (None, ln) for ln in lines]
    gutter_ok = sum(1 for ln_no, _ in parsed if ln_no is not None) >= int(n * 0.8)
    norm_lines = [txt for _, txt in parsed]

    state = _load_index(store_id, transcript_path=transcript_path, call_id=call_id)
    file_id = _sha256_16(full_path)
    prev_list = state["files"].get(file_id)
    prev_windows: set[str] = set(prev_list) if isinstance(prev_list, list) else set()

    # Build sliding window hashes for this read.
    cur_windows: list[str] = [
        _window_hash(norm_lines[i:i + WINDOW_LINES])
        for i in range(0, n - WINDOW_LINES + 1)
    ]

    if not prev_windows:
        # First time this file is seen in this session/epoch: record and pass through verbatim!
        _remember(store_id, state, stdout, file_id=file_id, windows=cur_windows)
        return None

    # Mark lines belonging to any previously-seen window.
    matched = [False] * n
    for i, wh in enumerate(cur_windows):
        if wh in prev_windows:
            for k in range(i, i + WINDOW_LINES):
                matched[k] = True

    from visibility_rule import is_error_or_failure_line

    # Force-keep anchors, critical lines, and changed/new lines (+ CONTEXT_RADIUS).
    keep = [False] * n
    for i in range(min(ANCHOR_LINES, n)):
        keep[i] = True
    for i in range(max(0, n - ANCHOR_LINES), n):
        keep[i] = True
    for i, ln in enumerate(lines):
        if not matched[i] or is_error_or_failure_line(ln):
            lo = max(0, i - CONTEXT_RADIUS)
            hi = min(n, i + CONTEXT_RADIUS + 1)
            for k in range(lo, hi):
                keep[k] = True

    # Build output replacing contiguous unkept runs >= MIN_ELIDE_LINES and >= MIN_ELIDE_CHARS.
    first_no = None if numbered or all(keep) else file_line_of_output(stages, cleaned, full_path)
    out_lines: list[str] = []
    hidden_total = 0
    i = 0
    while i < n:
        if keep[i]:
            out_lines.append(lines[i])
            i += 1
            continue
        j = i
        run_chars = 0
        while j < n and not keep[j]:
            run_chars += len(lines[j])
            j += 1
        run_len = j - i
        if run_len >= MIN_ELIDE_LINES and run_chars >= MIN_ELIDE_CHARS:
            if gutter_ok and parsed[i][0] is not None and parsed[j - 1][0] is not None:
                where = f"lines {parsed[i][0]}-{parsed[j - 1][0]} unchanged in {basename}"
            elif first_no is not None:
                where = f"lines {first_no + i}-{first_no + j - 1} unchanged in {basename}"
            else:
                where = f"lines {i + 1}-{j} of this output, unchanged in {basename}"
            out_lines.append(f"... {run_len} lines omitted ({where}, already shown earlier) ...")
            hidden_total += run_len
        else:
            out_lines.extend(lines[i:j])
        i = j

    # Merge new windows into index regardless so future reads benefit from any newly shown lines.
    _remember(store_id, state, stdout, file_id=file_id, windows=cur_windows)

    if hidden_total <= 0:
        return None
    preview = "\n".join(out_lines)
    orig_tok = _est_tokens(cleaned)
    prev_tok = _est_tokens(preview)
    saved = orig_tok - prev_tok
    if orig_tok <= 0 or saved < MIN_SAVINGS_TOKENS or (saved / orig_tok) < MIN_SAVINGS_RATIO:
        return None
    return preview


# ---------------------------------------------------------------------------
# Class 2: Bash search lossless prefix factoring + duplicate/compound shrink
# ---------------------------------------------------------------------------

_SEARCH_CMD_TOKEN_RE = re.compile(
    r"(?:^|[;&|\n]\s*)(?:env\s+)?(?:[A-Za-z_]\w*=\S+\s+)*"
    r"(?:(?:[a-zA-Z0-9_./-]+/)?(?:grep|ggrep|egrep|fgrep|rg|ag|ack)\b|git\s+(?:-C\s+\S+\s+)*grep\b)"
)


def is_search_command(command: str) -> bool:
    """True when ``command`` actually invokes a search tool (grep/rg/ag/ack/git grep)."""
    return bool(command and _SEARCH_CMD_TOKEN_RE.search(command))


def _match_search_line(ln: str) -> Optional[tuple[str, int, str, str]]:
    """Return ``(fname, lineno, sep, body)`` for ``file:line:body`` or ``file-line-body``."""
    m = _SEARCH_HIT_RE.match(ln)
    if m:
        return m.group(1), int(m.group(2)), ":", m.group(3)
    mc = _SEARCH_CTX_RE.match(ln)
    if mc:
        return mc.group(1), int(mc.group(2)), "-", mc.group(3)
    return None


def is_single_producer_command(command: str) -> bool:
    """True when ``command`` has at most one output-producing command/pipeline
    (ignoring harmless ``cd``/``export``/``set``/assignments, trailing ``|| true``/``|| :``,
    and at most one literal ``echo <marker>`` boundary).

    Multi-producer chains such as ``grep ... && ls -la`` or ``rg ... && echo X && du``
    return False so no single-class shrinker can reorder or drop mixed output.
    """
    stages = _split_stages(command)
    if not stages:
        return False
    # Group pipeline stages (`|`, `|&`) into statements separated by `&&`, `||`, `;`.
    stmts: list[tuple[str, list[list[str]]]] = []
    for sep, toks in stages:
        if sep in ("|", "|&") and stmts:
            stmts[-1][1].append(toks)
        else:
            stmts.append((sep, [toks]))
    producers = 0
    echo_boundaries = 0
    for idx, (sep, pipe_stages) in enumerate(stmts):
        cleaned_pipe: list[list[str]] = []
        for st in pipe_stages:
            c = _strip_stage_wrappers(st)
            if c is None:
                return False
            if c:
                cleaned_pipe.append(c)
        if not cleaned_pipe:
            continue
        if len(cleaned_pipe) == 1:
            head = cleaned_pipe[0][0]
            args = cleaned_pipe[0][1:]
            if sep == "||" and idx == len(stmts) - 1 and head in ("true", ":") and not args:
                continue
            if head == "cd" and len(args) <= 1 and args != ["-"]:
                continue
            if head == "export" and args and all(_ASSIGN_RE.match(t) for t in args):
                continue
            if head == "set" and args:
                continue
            if (
                head == "echo"
                and len(args) == 1
                and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", args[0])
                and echo_boundaries == 0
            ):
                echo_boundaries += 1
                continue
        producers += 1
        if producers > 1:
            return False
    return producers == 1


def is_search_shaped_output(stdout: str, command: str = "") -> tuple[bool, bool]:
    """Return ``(is_search_shaped, is_compound_or_wrapped)`` cheaply.

    ``is_compound_or_wrapped`` is True when the command has shell chaining/loops
    that bypassed the standard single-command search compressor.
    """
    if not stdout or len(stdout) < MIN_SEARCH_CHARS or _is_binary_like(stdout):
        return False, False
    lines = [ln for ln in _strip_ansi(stdout).splitlines() if ln.strip() and ln.strip() != "--"]
    if len(lines) < MIN_SEARCH_LINES:
        return False, False
    sample = lines[:80]
    colon_hits = sum(1 for ln in sample if _SEARCH_HIT_RE.match(ln))
    ctx_hits = sum(1 for ln in sample if _SEARCH_CTX_RE.match(ln))
    if colon_hits < 3 or (colon_hits + ctx_hits) < max(8, int(len(sample) * 0.60)):
        return False, False
    cmd = command or ""
    is_compound = any(op in cmd for op in ("&&", "||", ";", "\n", "for ", "while ")) or (
        "|" in cmd and not cmd.strip().startswith(("grep ", "rg ", "egrep ", "fgrep ", "git grep "))
    )
    return True, is_compound


def _format_range(nums: list[int]) -> str:
    if not nums:
        return "content omitted"
    lo, hi = min(nums), max(nums)
    return f"line {lo}" if lo == hi else f"lines {lo}-{hi}"


def shrink_search_output(
    command: str,
    stdout: str,
    *,
    store_id: str,
    transcript_path: str = "",
    call_id: str = "",
    allow_cap: Optional[bool] = None,
) -> Optional[str]:
    """Reversibly shrink Bash search output via lossless path-prefix factoring,
    session duplicate-match elision, and (for compound searches) per-file capping.

    Preserves every strict-critical hit (FATAL/Traceback/panic/non-zero exit),
    every error context line, and every non-match diagnostic line verbatim.
    """
    if not is_single_producer_command(command):
        return None
    is_srch, is_comp = is_search_shaped_output(stdout, command)
    if not is_srch:
        return None
    cleaned = _strip_ansi(stdout)
    raw_lines = cleaned.splitlines()

    from visibility_rule import is_error_or_failure_line, is_search_match_line, is_strict_critical_line

    # Parse into ordered per-file groups while preserving non-match lines.
    files_order: list[str] = []
    file_hits: dict[str, list[tuple[int, str, str, str]]] = {}  # fname -> [(lineno, sep, body, raw_line)]
    non_matches: list[str] = []
    has_context = False

    for ln in raw_lines:
        if not ln.strip():
            continue
        if ln.strip() == "--":
            continue
        if is_search_match_line(ln):
            m = _SEARCH_HIT_RE.match(ln)
            if m:
                fname, lno_s, body = m.group(1), m.group(2), m.group(3)
                if fname not in file_hits:
                    files_order.append(fname)
                    file_hits[fname] = []
                file_hits[fname].append((int(lno_s), ":", body, ln))
                continue
        mc = _SEARCH_CTX_RE.match(ln)
        if mc:
            fname, lno_s, body = mc.group(1), mc.group(2), mc.group(3)
            if fname not in file_hits:
                files_order.append(fname)
                file_hits[fname] = []
            file_hits[fname].append((int(lno_s), "-", body, ln))
            has_context = True
            continue
        non_matches.append(ln)

    total_matches = sum(len(v) for v in file_hits.values())
    if total_matches < MIN_SEARCH_LINES:
        return None

    state = _load_index(store_id, transcript_path=transcript_path, call_id=call_id)
    prev_search: set[str] = set(state.get("search", []))
    # Explicit allow_cap=False forbids capping (e.g. explicit `| head -n N` or context searches).
    if allow_cap is False or has_context:
        cap_enabled = False
    elif allow_cap is True:
        cap_enabled = True
    else:
        cap_enabled = is_comp

    out_lines: list[str] = []
    new_hashes: list[str] = []
    hidden_matches = 0
    shown_files = 0
    elided_dups = 0

    for fname in files_order:
        hits = file_hits[fname]
        if cap_enabled and shown_files >= COMPOUND_MAX_FILES:
            crit_here = [raw for _, _, _, raw in hits if is_strict_critical_line(raw)]
            hidden_here = len(hits) - len(crit_here)
            hidden_matches += hidden_here
            loc = _format_range([lno for lno, _, _, raw in hits if not is_strict_critical_line(raw)])
            out_lines.append(f"  {fname}: {len(hits)} matches ({loc}, content omitted)")
            out_lines.extend(crit_here)
            continue

        shown_files += 1
        seen_flags = [
            (not is_strict_critical_line(raw))
            and (not (sep == "-" and is_error_or_failure_line(raw)))
            and (_sha1_16(raw) in prev_search)
            for _, sep, _, raw in hits
        ]

        file_block: list[str] = []
        i = 0
        m_count = len(hits)
        kept_in_file = 0
        capped_nums: list[int] = []
        while i < m_count:
            lno, sep, body, raw = hits[i]
            if is_strict_critical_line(raw) or (sep == "-" and is_error_or_failure_line(raw)):
                file_block.append(raw)
                new_hashes.append(_sha1_16(raw))
                i += 1
                continue
            if seen_flags[i]:
                j = i
                while j < m_count and seen_flags[j]:
                    j += 1
                run_len = j - i
                if run_len >= MIN_DUP_MATCH_RUN:
                    loc = _format_range([hits[k][0] for k in range(i, j)])
                    file_block.append(
                        f"  ... {run_len} more matches in {fname} ({loc}, already shown earlier) ..."
                    )
                    hidden_matches += run_len
                    elided_dups += run_len
                    i = j
                    continue
            if cap_enabled and kept_in_file >= COMPOUND_MAX_PER_FILE:
                capped_nums.append(lno)
                hidden_matches += 1
                i += 1
                continue
            file_block.append(f"  {lno}{sep}{body}")
            new_hashes.append(_sha1_16(raw))
            kept_in_file += 1
            i += 1

        if capped_nums:
            file_block.append(
                f"  ... {len(capped_nums)} more matches in {fname} ({_format_range(capped_nums)}) ..."
            )

        out_lines.append(f"{fname}:")
        out_lines.extend(file_block)
        if has_context:
            out_lines.append("--")

    # Lossless invariant: never drop any non-match / boundary / other-output line.
    if non_matches:
        out_lines.append("")
        out_lines.extend(non_matches)

    mode_note = "path-grouped"
    if elided_dups > 0:
        mode_note += f", {elided_dups} duplicate matches already shown earlier omitted"
    if cap_enabled and shown_files < len(files_order):
        mode_note += f", plus {len(files_order) - shown_files} more files with matches listed"
    header = (
        f"[Search results: {total_matches} matches across {len(files_order)} files "
        f"({mode_note}). ALL matching filenames listed.]"
    )
    preview = header + "\n" + "\n".join(out_lines)

    from post_run_classify import echo_boundary_preserved
    if not echo_boundary_preserved(command, cleaned, preview):
        return None

    # Persist newly delivered match hashes to session index.
    if new_hashes:
        _remember(store_id, state, stdout, search=new_hashes)

    orig_tok = _est_tokens(cleaned)
    prev_tok = _est_tokens(preview)
    saved = orig_tok - prev_tok
    if orig_tok <= 0 or saved < MIN_SAVINGS_TOKENS or (saved / orig_tok) < MIN_SAVINGS_RATIO:
        return None
    return preview


# ---------------------------------------------------------------------------
# PostToolUse hook adapter (protected archive + safety gate + verified delivery)
# ---------------------------------------------------------------------------

def _deliver_shrunk(
    command: str,
    raw_stdout: str,
    preview: str,
    *,
    feature: str,
    exit_code: Optional[int],
    nudge: Optional[str],
) -> Optional[str]:
    from visibility_rule import archived_preview
    return archived_preview(
        command,
        raw_stdout,
        preview,
        feature=feature,
        exit_code=exit_code,
        nudge=nudge,
    )


def try_carry_file_read_shrink(
    command: str,
    stdout: str,
    payload: dict[str, Any],
    *,
    store_id: str,
    exit_code: Optional[int] = 0,
    nudge: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    """Try Class 1 shrink. Returns ``(delivered_stdout, cleaned_orig)`` or ``None``."""
    try:
        if exit_code not in (None, 0):
            return None
        if not stdout or len(stdout) < MIN_FILE_READ_CHARS:
            return None
        cwd = str(payload.get("cwd", "") or "") if isinstance(payload, dict) else ""
        tpath = context_transcript(payload)
        preview = shrink_file_read_output(
            command,
            stdout,
            store_id=store_id,
            cwd=cwd,
            transcript_path=tpath,
            call_id=str(payload.get("tool_use_id") or ""),
        )
        if not preview:
            return None
        delivered = _deliver_shrunk(
            command, stdout, preview, feature=FEATURE_FILE_READ, exit_code=exit_code, nudge=nudge,
        )
        if delivered is None:
            return None
        return delivered, _strip_ansi(stdout)
    except Exception:
        return None


def try_carry_search_shrink(
    command: str,
    stdout: str,
    payload: dict[str, Any],
    *,
    store_id: str,
    exit_code: Optional[int] = 0,
    nudge: Optional[str] = None,
    allow_cap: Optional[bool] = None,
) -> Optional[tuple[str, str]]:
    """Try Class 2 shrink. Returns ``(delivered_stdout, cleaned_orig)`` or ``None``."""
    try:
        if exit_code not in (None, 0):
            return None
        if not stdout or len(stdout) < MIN_SEARCH_CHARS:
            return None
        tpath = context_transcript(payload)
        preview = shrink_search_output(
            command,
            stdout,
            store_id=store_id,
            transcript_path=tpath,
            call_id=str(payload.get("tool_use_id") or ""),
            allow_cap=allow_cap,
        )
        if not preview:
            return None
        delivered = _deliver_shrunk(
            command, stdout, preview, feature=FEATURE_SEARCH, exit_code=exit_code, nudge=nudge,
        )
        if delivered is None:
            return None
        return delivered, _strip_ansi(stdout)
    except Exception:
        return None
