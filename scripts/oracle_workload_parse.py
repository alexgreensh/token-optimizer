"""Parsing helpers for scripts/oracle_workload.py.

Extracts privacy-safe tool names, Bash command families, Codex wrappers,
edit invalidations, prefix/injection metadata, search numbered lines, and
lossless adjacent-run search grouping. File-read extraction lives in
scripts/oracle_workload_reads.py.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import shlex
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay

_SAFE_TOOL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,31}$")
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,39}$")
_KNOWN_MODEL_PREFIXES = (
    "claude-", "gpt-", "o1", "o3", "o4", "codex", "gemini-", "opus", "sonnet", "haiku", "fable", "mythos",
)
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_VERSIONED_BIN_RE = re.compile(r"^(python[23]|ruby|perl|php|node|gcc|clang|g\+\+)(?:[.-]?\d+)+$")
_SEARCH_HIT_RE = re.compile(r"^([^\s\r\n:][^:\r\n]*):(\d+):(.*)$")
_SEARCH_CTX_RE = re.compile(r"^([^\s\r\n-][^-\r\n]*)-(\d+)-(.*)$")
_SINGLE_HIT_RE = re.compile(r"^(\d+):(.*)$")
_SINGLE_CTX_RE = re.compile(r"^(\d+)-(.*)$")
_PATCH_HEADER_RE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$")
_CODEX_EXIT_RE = re.compile(r"(?:^|\n)(?:Exit code|Process exited with code)\s*:?\s*(-?\d+)\b")
_CODEX_START_EXIT_RE = re.compile(r"^(?:Exit code|Process exited with code)\s*:?\s*(-?\d+)\b")
_CODEX_WRAPPER_RE = re.compile(
    r"^(?:Chunk ID:[^\n]*\n|Wall time:[^\n]*\n|Exit code[^\n]*\n|"
    r"Process exited with code[^\n]*\n|Original token count:[^\n]*\n)+Output:\n",
)
_SYS_REMINDER_RE = re.compile(r"\n?<system-reminder>[\s\S]*?</system-reminder>\s*$")
_SYS_REMINDER_ANY_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>")
_STDERR_REDIR_RE = re.compile(r"^2>>?.*$")
_EXPAND_CMD_RE = re.compile(r"\bmeasure\.py\s+(?:--runtime\s+\S+\s+)?expand\b")
_INJECTED_CODEX_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<user_instructions>",
    "<INSTRUCTIONS>",
)

KNOWN_COMMAND_FAMILIES = frozenset({
    "sed", "gsed", "grep", "ggrep", "egrep", "fgrep", "rg", "ag", "ack", "sg",
    "cat", "bat", "nl", "head", "tail", "less", "more", "awk", "gawk", "cut",
    "sort", "uniq", "wc", "tr", "find", "gfind", "fd", "ls", "eza", "exa",
    "tree", "stat", "file", "diff", "colordiff", "delta", "patch", "jq", "yq",
    "xargs", "tee", "echo", "printf", "mkdir", "rm", "mv", "cp", "chmod",
    "chown", "touch", "ln", "pwd", "cd", "which", "type", "test", "true",
    "false", "curl", "wget", "ssh", "scp", "rsync", "tar", "zip", "unzip",
    "gzip", "gunzip", "bzip2", "xz", "zstd", "git", "gh", "hg", "svn",
    "python", "python2", "python3", "pytest", "pip", "pip3", "uv", "ruff",
    "mypy", "flake8", "black", "isort", "pylint", "pyright", "basedpyright",
    "poetry", "pdm", "hatch", "tox", "nox", "coverage", "node", "npm", "npx",
    "pnpm", "yarn", "bun", "deno", "tsc", "eslint", "prettier", "biome",
    "vitest", "jest", "playwright", "cypress", "next", "vite", "webpack",
    "esbuild", "rollup", "turbo", "cargo", "rustc", "rustup", "rustfmt",
    "clippy", "go", "gofmt", "make", "cmake", "ninja", "meson", "bazel",
    "gcc", "clang", "g++", "java", "javac", "mvn", "gradle", "ruby", "bundle",
    "rspec", "php", "composer", "swift", "xcodebuild", "dotnet", "elixir",
    "mix", "zig", "dart", "flutter", "docker", "podman", "kubectl", "helm",
    "terraform", "aws", "gcloud", "az", "wrangler", "vercel", "flyctl",
    "sqlite3", "psql", "mysql", "redis-cli", "ps", "pgrep", "pkill", "kill",
    "lsof", "df", "du", "top", "uname", "date", "sleep", "bash", "sh", "zsh",
    "perl", "bc", "open", "pbcopy", "pbpaste", "watch", "env", "export",
    "source", "dirname", "basename", "realpath", "readlink", "mktemp",
    "shasum", "sha256sum", "md5", "base64", "xxd", "hexdump", "strings",
    "openssl", "gpg", "brew", "apt", "apt-get", "nix", "systemctl",
    "launchctl", "ping", "dig", "nc", "ffmpeg", "pandoc", "cloc", "tokei",
    "hyperfine", "pre-commit", "just", "direnv", "mise", "asdf", "adb",
    "split", "comm", "cmp", "paste", "join", "fold", "fmt", "column", "dd",
    "for", "while", "if", "set", "unset",
})

_WRAPPER_CMDS = frozenset({"env", "time", "command", "builtin", "exec", "nohup"})


@dataclass
class FileEditInfo:
    file_key: str
    old_lines: Optional[list[str]]  # None for full overwrite or unknown range


@dataclass
class SearchInfo:
    is_search: bool
    target_files: set[str]
    has_repeated_prefix: bool
    reversible_savings_tokens: int
    reconstruction_ok: bool
    numbered_lines: list[tuple[str, int, str, str, tuple[int, int]]] = field(default_factory=list)
    grouping_items: list[tuple[Optional[str], str, str, tuple[int, int]]] = field(default_factory=list)
    span_in_body: bool = False
    body_text: Optional[str] = None


def safe_tool_name(name: str) -> str:
    if name.startswith("mcp__"):
        return "mcp"
    return name if _SAFE_TOOL_RE.fullmatch(name) else "other"


def safe_ext(path: str) -> str:
    if not path:
        return "(none)"
    base = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if "." not in base or (base.startswith(".") and base.count(".") == 1):
        return "(none)"
    ext = "." + base.rsplit(".", 1)[-1].lower()
    return ext if _SAFE_EXT_RE.fullmatch(ext) else "(other)"


def safe_model_name(model: str) -> str:
    if not isinstance(model, str) or not model.strip():
        return "unknown"
    m = model.strip()
    if "/" in m or "\\" in m or not _SAFE_MODEL_RE.fullmatch(m):
        return "other_model"
    low = m.lower()
    return m if any(low.startswith(p) for p in _KNOWN_MODEL_PREFIXES) else "other_model"


def norm_path(path: str, cwd: str = "") -> str:
    p = (path or "").strip().strip("'\"").replace("\\", "/")
    if not p:
        return ""
    if p.startswith("./") and cwd:
        p = cwd.rstrip("/") + "/" + p[2:]
    elif not p.startswith("/") and not re.match(r"^[A-Za-z]:/", p) and cwd:
        p = cwd.rstrip("/") + "/" + p
    parts: list[str] = []
    anchored = p.startswith("/")
    for seg in p.split("/"):
        if not seg or seg == ".":
            continue
        if seg == ".." and parts and parts[-1] != "..":
            parts.pop()
        else:
            parts.append(seg)
    return ("/" if anchored else "") + "/".join(parts)


def strip_system_reminder(raw: str) -> tuple[str, str]:
    m = _SYS_REMINDER_RE.search(raw)
    if not m:
        return raw, ""
    return raw[:m.start()], raw[m.start():]


def split_embedded_reminders(text: str) -> tuple[str, str]:
    if "<system-reminder>" not in text:
        return text, ""
    rems = _SYS_REMINDER_ANY_RE.findall(text)
    if not rems:
        return text, ""
    clean = _SYS_REMINDER_ANY_RE.sub("", text).strip()
    return clean, "\n".join(rems)


def is_expand_command(call: Any) -> bool:
    if call.name != "Bash":
        return False
    cmd = call.args.get("command")
    return isinstance(cmd, str) and bool(_EXPAND_CMD_RE.search(cmd))


def split_line_eol(line_with_eol: str) -> tuple[str, str]:
    if line_with_eol.endswith("\r\n"):
        return line_with_eol[:-2], "\r\n"
    if line_with_eol.endswith(("\n", "\r")):
        return line_with_eol[:-1], line_with_eol[-1]
    return line_with_eol, ""


def strip_stderr_redirects(args: list[str]) -> tuple[list[str], bool]:
    """Strip harmless stderr redirections; return True if stdout/stdin redirect present."""
    clean: list[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a in ("2>&1", ">&2"):
            i += 1
            continue
        if a in ("2>", "2>>"):
            i += 2
            continue
        if _STDERR_REDIR_RE.match(a):
            i += 1
            continue
        if a in (">", ">>", "1>", "1>>", "&>", "&>>", "<") or a.startswith((">", "1>", "&>", "<")):
            return [], True
        clean.append(a)
        i += 1
    return clean, False


def _split_shell_tokens(command: str) -> list[str]:
    if not command or not isinstance(command, str):
        return []
    try:
        lexer = shlex.shlex(command, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        return list(lexer)
    except ValueError:
        return command.split()


def _split_shell_stages(tokens: list[str]) -> list[tuple[str, list[str]]]:
    stages: list[tuple[str, list[str]]] = []
    cur: list[str] = []
    sep = ""
    for tok in tokens:
        if tok in ("&&", "||", ";", "|", "|&"):
            if cur:
                stages.append((sep, cur))
                cur = []
            sep = tok
            continue
        if tok.endswith(";") and len(tok) > 1:
            cur.append(tok[:-1])
            stages.append((sep, cur))
            cur = []
            sep = ";"
            continue
        cur.append(tok)
    if cur:
        stages.append((sep, cur))
    return stages


def _strip_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("(", "{", "!") or _ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = tok.replace("\\", "/").rsplit("/", 1)[-1]
        if base in _WRAPPER_CMDS and idx + 1 < len(tokens):
            idx += 1
            while base == "env" and idx < len(tokens) and (
                tokens[idx].startswith("-") or _ASSIGN_RE.match(tokens[idx])
            ):
                idx += 1
            continue
        if base == "nice" and idx + 1 < len(tokens):
            idx += 1
            if idx < len(tokens) and tokens[idx] == "-n" and idx + 1 < len(tokens):
                idx += 2
            elif idx < len(tokens) and re.fullmatch(r"-\d+", tokens[idx]):
                idx += 1
            continue
        if base == "timeout" and idx + 2 < len(tokens):
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            if idx < len(tokens):
                idx += 1
            continue
        break
    return tokens[idx:]


def resolve_stages_and_cwd(command: str, base_cwd: str) -> tuple[list[tuple[str, list[str]]], str]:
    stages = _split_shell_stages(_split_shell_tokens(command))
    cwd = base_cwd
    cleaned = [(sep, _strip_wrappers(stage)) for sep, stage in stages]
    cleaned = [(sep, st) for sep, st in cleaned if st]
    if len(cleaned) >= 2 and cleaned[0][1][0] == "cd" and cleaned[1][0] in ("&&", ";"):
        if len(cleaned[0][1]) >= 2:
            cwd = norm_path(cleaned[0][1][1], cwd)
        cleaned = cleaned[1:]
    return cleaned, cwd


def extract_bash_family(command: str) -> str:
    """Return privacy-safe Bash command family (first program name only)."""
    stages, _ = resolve_stages_and_cwd(command, "")
    if not stages:
        return "unknown"
    base = stages[0][1][0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    m = _VERSIONED_BIN_RE.match(base)
    if m:
        base = m.group(1)
    return base if base in KNOWN_COMMAND_FAMILIES else "other"


def strip_codex_wrapper(raw: str) -> tuple[str, bool, int, bool]:
    """Unwrap Codex text or JSON exec envelope.

    Returns (body_text, nonzero_exit, body_offset_in_raw, span_in_body).
    """
    stripped = raw.lstrip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and any(k in obj for k in ("output", "stdout", "metadata", "exit_code", "returncode")):
            meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
            code = obj.get("exit_code")
            if code is None:
                code = obj.get("returncode")
            if code is None:
                code = obj.get("exitCode")
            if code is None:
                code = meta.get("exit_code")
            if code is None:
                code = meta.get("returncode")
            nonzero = isinstance(code, int) and not isinstance(code, bool) and code != 0
            if isinstance(obj.get("output"), str):
                return obj["output"], nonzero, 0, True
            if isinstance(obj.get("stdout"), str):
                return obj["stdout"], nonzero, 0, True
            if nonzero:
                return "", True, 0, True

    m_wrap = _CODEX_WRAPPER_RE.match(raw)
    if m_wrap:
        header = raw[:m_wrap.end()]
        m_exit = _CODEX_EXIT_RE.search(header)
        nonzero = bool(m_exit and int(m_exit.group(1)) != 0)
        return raw[m_wrap.end():], nonzero, m_wrap.end(), False

    m_start = _CODEX_START_EXIT_RE.match(raw)
    if m_start and int(m_start.group(1)) != 0:
        return raw, True, 0, False
    return raw, False, 0, False


def _extract_patch_edits(patch_text: str, cwd: str) -> list[FileEditInfo]:
    edits: list[FileEditInfo] = []
    cur_file: Optional[str] = None
    cur_action: Optional[str] = None
    cur_lines: list[str] = []

    def _flush() -> None:
        if cur_file:
            edits.append(FileEditInfo(norm_path(cur_file, cwd), cur_lines[:] if cur_action == "Update" else None))

    for ln in patch_text.splitlines():
        m = _PATCH_HEADER_RE.match(ln)
        if m:
            _flush()
            cur_action, cur_file, cur_lines = m.group(1), m.group(2).strip(), []
        elif cur_file and cur_action == "Update" and ln.startswith((" ", "-")):
            cur_lines.append(ln[1:])
    _flush()
    return edits


def extract_edits(call: Any, session_cwd: str) -> list[FileEditInfo]:
    if call.error:
        return []
    name, args = call.name, call.args
    if name == "Edit":
        fp = args.get("file_path")
        if isinstance(fp, str) and fp.strip():
            old = args.get("old_string")
            return [FileEditInfo(norm_path(fp, session_cwd), old.splitlines() if isinstance(old, str) and old else [])]
    elif name == "MultiEdit":
        fp = args.get("file_path")
        if isinstance(fp, str) and fp.strip():
            old_lines: list[str] = []
            for item in args.get("edits") or []:
                if isinstance(item, dict) and isinstance(item.get("old_string"), str):
                    old_lines.extend(item["old_string"].splitlines())
            return [FileEditInfo(norm_path(fp, session_cwd), old_lines)]
    elif name in ("Write", "NotebookEdit"):
        fp = args.get("file_path") or args.get("notebook_path")
        if isinstance(fp, str) and fp.strip():
            return [FileEditInfo(norm_path(fp, session_cwd), None)]
    elif name == "apply_patch":
        text = args.get("input", "")
        return _extract_patch_edits(text, session_cwd) if isinstance(text, str) and text else []
    elif name == "Bash":
        cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return []
        base_cwd = args.get("workdir") if isinstance(args.get("workdir"), str) else session_cwd
        stages, cwd = resolve_stages_and_cwd(cmd, base_cwd or "")
        out: list[FileEditInfo] = []
        for _, stage in stages:
            prog = stage[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
            if prog in ("sed", "gsed") and any(a == "-i" or a.startswith("-i") or a == "--in-place" for a in stage[1:]):
                for a in reversed(stage[1:]):
                    if not a.startswith("-") and not _STDERR_REDIR_RE.match(a):
                        out.append(FileEditInfo(norm_path(a, cwd), None))
                        break
            elif prog == "git" and len(stage) >= 2 and stage[1] in (
                "checkout", "reset", "pull", "merge", "rebase", "apply", "stash", "cherry-pick", "restore",
            ):
                out.append(FileEditInfo("*", None))
            elif prog == "patch":
                out.append(FileEditInfo("*", None))
            elif prog in ("rm", "mv", "cp", "tee"):
                for a in stage[1:]:
                    if not a.startswith("-") and not _STDERR_REDIR_RE.match(a):
                        out.append(FileEditInfo(norm_path(a, cwd), None))
            for idx, tok in enumerate(stage):
                if tok in (">", ">>", "1>", "1>>") and idx + 1 < len(stage):
                    out.append(FileEditInfo(norm_path(stage[idx + 1], cwd), None))
                elif tok.startswith(">") and len(tok) > 1 and not tok.startswith(">&"):
                    target = tok.lstrip(">")
                    if target:
                        out.append(FileEditInfo(norm_path(target, cwd), None))
        return out
    return []


def encode_adjacent_runs(items: list[tuple[Optional[str], str, str]]) -> str:
    """Losslessly factor adjacent repeated prefixes with counted @N headers."""
    out: list[str] = []
    n, i = len(items), 0
    while i < n:
        prefix = items[i][0]
        if prefix:
            j = i + 1
            while j < n and items[j][0] == prefix:
                j += 1
            if j - i >= 2:
                grouped = f"@{j - i} {prefix}\n" + "".join(items[k][1] for k in range(i, j))
                if len(grouped) < sum(len(items[k][2]) for k in range(i, j)):
                    out.append(grouped)
                    i = j
                    continue
        raw_ln = items[i][2]
        out.append("@" + raw_ln if raw_ln.startswith("@") else raw_ln)
        i += 1
    return "".join(out)


def decode_adjacent_runs(encoded: str) -> str:
    """Exact inverse of encode_adjacent_runs."""
    lines = encoded.splitlines(keepends=True)
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        if ln.startswith("@@"):
            out.append(ln[1:])
            i += 1
            continue
        if ln.startswith("@"):
            body, _ = split_line_eol(ln)
            sp = body.find(" ")
            if sp > 1 and body[1:sp].isdigit():
                count, prefix = int(body[1:sp]), body[sp + 1:]
                i += 1
                for _ in range(count):
                    if i >= n:
                        raise ValueError("truncated grouped run")
                    out.append(prefix + lines[i])
                    i += 1
                continue
        out.append(ln)
        i += 1
    return "".join(out)


def _search_single_file_and_flags(stage: list[str], cwd: str) -> tuple[Optional[str], bool]:
    args, _ = strip_stderr_redirects(stage[1:])
    only_matching = False
    value_flags = frozenset({
        "-e", "--regexp", "-f", "--file", "-g", "--glob", "-t", "--type", "-T", "--type-not",
        "-A", "-B", "-C", "--after-context", "--before-context", "--context", "-m", "--max-count",
        "--include", "--exclude", "--exclude-dir",
    })
    positionals: list[str] = []
    has_e = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positionals.extend(args[i + 1:])
            break
        if a == "--only-matching":
            only_matching = True
            i += 1
            continue
        if a in value_flags:
            if a in ("-e", "--regexp", "-f", "--file"):
                has_e = True
            i += 2
            continue
        if a.startswith("-") and not a.startswith("--"):
            if "o" in a[1:]:
                only_matching = True
            i += 1
            continue
        if a.startswith("--"):
            i += 1
            continue
        positionals.append(a)
        i += 1
    paths = positionals if has_e else positionals[1:]
    if len(paths) == 1:
        cand = norm_path(paths[0], cwd)
        if safe_ext(cand) != "(none)":
            return cand, only_matching
    return None, only_matching


def analyze_search_output(call: Any, raw: str, session_cwd: str) -> Optional[SearchInfo]:
    if call.error:
        return None
    is_search, cwd, target_files = False, session_cwd, set()
    single_file: Optional[str] = None
    only_matching = False
    if call.name in ("Grep", "Glob"):
        is_search = True
        p = call.args.get("path")
        if isinstance(p, str) and p.strip():
            np = norm_path(p, session_cwd)
            if safe_ext(np) != "(none)":
                target_files.add(np)
                if call.name == "Grep":
                    single_file = np
    elif call.name == "Bash":
        cmd = call.args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        base_cwd = call.args.get("workdir") if isinstance(call.args.get("workdir"), str) else session_cwd
        stages, cwd = resolve_stages_and_cwd(cmd, base_cwd or "")
        if not stages:
            return None
        first = stages[0][1]
        prog = first[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
        is_search = prog in ("rg", "grep", "ggrep", "egrep", "fgrep", "ag", "ack", "find", "gfind", "fd") or (
            prog == "git" and len(first) >= 2 and first[1] in ("grep", "ls-files")
        )
        if is_search and prog in ("rg", "grep", "ggrep", "egrep", "fgrep"):
            single_file, only_matching = _search_single_file_and_flags(first, cwd)
            if single_file:
                target_files.add(single_file)
    if not is_search:
        return None

    body, body_off, span_in_body = raw, 0, False
    if call.name == "Bash":
        body, nonzero, body_off, span_in_body = strip_codex_wrapper(raw)
        if nonzero:
            return SearchInfo(True, target_files, False, 0, True)
    else:
        body, _ = strip_system_reminder(raw)

    lines_ke = body.splitlines(keepends=True)
    if not lines_ke:
        return SearchInfo(True, target_files, False, 0, True)

    base_off = 0 if span_in_body else body_off
    body_text = body if span_in_body else None
    hit_items_full: list[tuple[Optional[str], str, str, tuple[int, int]]] = []
    numbered_lines: list[tuple[str, int, str, str, tuple[int, int]]] = []
    file_counts: Counter = Counter()
    pos = base_off
    for ln in lines_ke:
        span = (pos, pos + len(ln))
        pos += len(ln)
        text, eol = split_line_eol(ln)
        m = _SEARCH_HIT_RE.match(text)
        if m and ("/" in m.group(1) or "\\" in m.group(1) or "." in m.group(1)):
            path = m.group(1)
            fk = norm_path(path, cwd)
            file_counts[path] += 1
            target_files.add(fk)
            hit_items_full.append((path, f":{m.group(2)}:{m.group(3)}{eol}", ln, span))
            if not only_matching:
                numbered_lines.append((fk, int(m.group(2)), m.group(3), text, span))
            continue
        mc = _SEARCH_CTX_RE.match(text)
        if mc and ("/" in mc.group(1) or "\\" in mc.group(1) or "." in mc.group(1)):
            path = mc.group(1)
            fk = norm_path(path, cwd)
            file_counts[path] += 1
            target_files.add(fk)
            hit_items_full.append((path, f"-{mc.group(2)}-{mc.group(3)}{eol}", ln, span))
            if not only_matching:
                numbered_lines.append((fk, int(mc.group(2)), mc.group(3), text, span))
            continue
        if single_file and not only_matching:
            ms = _SINGLE_HIT_RE.match(text) or _SINGLE_CTX_RE.match(text)
            if ms:
                numbered_lines.append((single_file, int(ms.group(1)), ms.group(2), text, span))
        hit_items_full.append((None, ln, ln, span))

    if file_counts:
        has_rep = any(c >= 2 for c in file_counts.values())
        plain_items = [(p, suf, ln) for p, suf, ln, _ in hit_items_full]
        encoded = encode_adjacent_runs(plain_items)
        recon_ok = decode_adjacent_runs(encoded) == body
        savings = max(0, _replay.estimate(body) - _replay.estimate(encoded)) if (has_rep and recon_ok) else 0
        return SearchInfo(
            True, target_files, has_rep, savings, recon_ok,
            numbered_lines=numbered_lines, grouping_items=hit_items_full,
            span_in_body=span_in_body, body_text=body_text,
        )

    dir_items_full: list[tuple[Optional[str], str, str, tuple[int, int]]] = []
    dir_counts: Counter = Counter()
    pos = base_off
    for ln in lines_ke:
        span = (pos, pos + len(ln))
        pos += len(ln)
        text, eol = split_line_eol(ln)
        stripped = text.strip()
        if stripped and ("/" in stripped or "\\" in stripped) and " " not in stripped:
            sep_idx = max(text.rfind("/"), text.rfind("\\"))
            if sep_idx > 0:
                prefix = text[:sep_idx + 1]
                dir_counts[prefix] += 1
                target_files.add(norm_path(stripped, cwd))
                dir_items_full.append((prefix, text[sep_idx + 1:] + eol, ln, span))
                continue
        dir_items_full.append((None, ln, ln, span))

    if any(c >= 2 for c in dir_counts.values()):
        plain_items = [(p, suf, ln) for p, suf, ln, _ in dir_items_full]
        encoded = encode_adjacent_runs(plain_items)
        recon_ok = decode_adjacent_runs(encoded) == body
        savings = max(0, _replay.estimate(body) - _replay.estimate(encoded)) if recon_ok else 0
        return SearchInfo(
            True, target_files, True, savings, recon_ok,
            numbered_lines=numbered_lines, grouping_items=dir_items_full,
            span_in_body=span_in_body, body_text=body_text,
        )
    return SearchInfo(
        True, target_files, False, 0, True,
        numbered_lines=numbered_lines, grouping_items=[],
        span_in_body=span_in_body, body_text=body_text,
    )


def _record_content_piece(seen_hashes: set[str], value: Any) -> int:
    sized = _replay.size_content(value)
    if sized.total_tokens <= 0:
        return 0
    norm = sized.clean_text.strip() or f"media:{sized.media_blocks}:{sized.media_tokens}"
    digest = hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()
    if digest in seen_hashes:
        return 0
    seen_hashes.add(digest)
    return sized.total_tokens


def extract_prefix_and_injections(row: dict, seen_hashes: set[str]) -> tuple[int, int]:
    """Return (recurring_prefix_tokens, injection_tokens) deduplicated by content hash."""
    prefix_tok, inj_tok = 0, 0
    rtype = row.get("type")
    if rtype == "attachment" and isinstance(row.get("attachment"), dict):
        a = row["attachment"]
        atype = a.get("type")
        field_map = {
            "skill_listing": "content",
            "deferred_tools_delta": "addedLines",
            "mcp_instructions_delta": "addedBlocks",
            "agent_listing_delta": "addedLines",
        }
        if atype in field_map:
            prefix_tok += _record_content_piece(seen_hashes, a.get(field_map[atype], ""))
            if atype == "deferred_tools_delta":
                for item in a.get("surfacedDefinitions") or []:
                    if isinstance(item, dict) and item.get("definition"):
                        prefix_tok += _record_content_piece(seen_hashes, item["definition"])
        elif atype == "instructions":
            for item in a.get("files") or []:
                if isinstance(item, dict) and item.get("content"):
                    prefix_tok += _record_content_piece(seen_hashes, item["content"])
        elif atype == "hook_additional_context" and a.get("content"):
            tok = _record_content_piece(seen_hashes, a["content"])
            if a.get("hookEvent") == "SessionStart":
                prefix_tok += tok
            else:
                inj_tok += tok
    elif rtype == "system" and row.get("subtype") == "init":
        for fld in ("system", "system_prompt", "tools"):
            if row.get(fld):
                prefix_tok += _record_content_piece(seen_hashes, row[fld])
    elif rtype in ("session_meta", "turn_context") and isinstance(row.get("payload"), dict):
        payload = row["payload"]
        for fld in ("base_instructions", "developer_instructions", "tools"):
            if payload.get(fld):
                prefix_tok += _record_content_piece(seen_hashes, payload[fld])
    elif rtype == "response_item" and isinstance(row.get("payload"), dict):
        payload = row["payload"]
        if payload.get("type") == "message" and payload.get("role") == "user":
            sized_u = _replay.size_content(payload.get("content", ""))
            txt = sized_u.clean_text.strip()
            if txt.startswith(_INJECTED_CODEX_PREFIXES):
                inj_tok += _record_content_piece(seen_hashes, payload.get("content", ""))

    if rtype in ("assistant", "user", "session_meta") and isinstance(row.get("tools"), list) and row["tools"]:
        prefix_tok += _record_content_piece(seen_hashes, row["tools"])
    if isinstance(row.get("system"), (str, list)) and row["system"]:
        prefix_tok += _record_content_piece(seen_hashes, row["system"])
    return prefix_tok, inj_tok


def extract_prefix_tokens(row: dict, seen_hashes: set[str]) -> int:
    pfx, _ = extract_prefix_and_injections(row, seen_hashes)
    return pfx
