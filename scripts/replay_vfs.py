"""Per-session Virtual File System (VFS) for offline replay (scripts/bench_replay.py).

Reconstructs sandboxed virtual files strictly from content observed in-session
(full Read, Write, unambiguous Edit/MultiEdit on known content, and single-file
unranged Bash `cat` outputs). Never reads or stats real host paths.

Explicit state machine per normalized virtual path ``vpath``:
  - ``ABSENT``: never observed in this session; no file exists under ``vfs_root``.
  - ``KNOWN_FULL``: complete bytes known from in-session evidence, materialized
    atomically under ``vfs_root`` with strictly monotonic ``generation`` and
    ``mtime_ns``. Identical re-observations are strict no-ops (preserving inode
    and ``mtime_ns``).
  - ``UNKNOWN``: partial read on unknown file, failed/ambiguous Edit/MultiEdit,
    NotebookEdit, or destructive Bash mutation. Physical file is unlinked so
    hooks fail closed (``FileNotFoundError``).

Allowed transitions:
  - ``ABSENT``     -> ``KNOWN_FULL`` | ``UNKNOWN``
  - ``KNOWN_FULL`` -> ``KNOWN_FULL`` | ``UNKNOWN``
  - ``UNKNOWN``    -> ``KNOWN_FULL`` | ``UNKNOWN``

Invariants:
  1. Zero real-filesystem access outside ``vfs_root``.
  2. Mapped paths never contain ``..`` or private-path guard tokens
     (``.codex``, ``.claude``, ``projects``, ``token-optimizer``) while
     preserving relative directory equivalence and file extensions.
  3. ``generation`` and ``mtime_ns`` never go backwards; unchanged content
     never mutates ``mtime_ns`` or inode.
  4. Crash-consistent writes: temp file + ``os.fsync`` + ``os.utime`` +
     ``os.replace`` + parent dir ``os.fsync``.
  5. Fail-closed when content is unknown: never fabricate whole files from
     partial slices or unverified edits.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import posixpath
import re
import shlex
import tempfile
from typing import Any, Optional

STATE_ABSENT = "ABSENT"
STATE_KNOWN_FULL = "KNOWN_FULL"
STATE_UNKNOWN = "UNKNOWN"
VALID_STATES = frozenset({STATE_ABSENT, STATE_KNOWN_FULL, STATE_UNKNOWN})

_DEFAULT_VCWD = "/work"
_BASE_MTIME_NS = 1_700_000_000_000_000_000  # deterministic monotonic base
_MTIME_STEP_NS = 1_000_000_000  # +1s per distinct version

_PRIVATE_TOKENS = frozenset({".codex", ".claude", "projects", "token-optimizer"})
_SAFE_COMP_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,12}$")
_SYS_REMINDER_TAIL_RE = re.compile(
    r"(?:\r?\n)*(?:<system-reminder>[\s\S]*?</system-reminder>\s*)+$"
)
_READ_GUTTER_RE = re.compile(r"^\s*(\d+)\u2192(.*)$")
_CODEX_WRAPPER_RE = re.compile(
    r"^(?:Chunk ID:[^\n]*\n)?(?:Wall time:[^\n]*\n)?(?:Process exited with code \d+\n)?"
    r"(?:Original token count:[^\n]*\n)?Output:\n"
)
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_GLOB_CHARS = frozenset({"*", "?", "["})
_SAFE_SINK_REDIRS = frozenset({
    "/dev/null", "/dev/stderr", "/dev/stdout", "/dev/fd/1", "/dev/fd/2",
})
_READ_PATH_CMDS = frozenset({
    "cat", "sed", "gsed", "nl", "head", "tail", "bat", "less", "more", "wc",
})
_DESTRUCTIVE_CMDS = frozenset({"rm", "mv", "cp", "truncate"})
_GLOBAL_INVALIDATE_GIT_SUBS = frozenset({"checkout", "reset", "restore", "apply", "stash", "pull", "merge", "rebase"})


@dataclass
class VFSRecord:
    state: str
    vpath: str
    vfs_path: Path
    content: Optional[str] = None
    generation: int = 0
    mtime_ns: int = 0


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_write_bytes(path: Path, data: bytes, mtime_ns: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".vfs-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.utime(tmp_name, ns=(mtime_ns, mtime_ns))
        os.replace(tmp_name, str(path))
        _fsync_dir(path.parent)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _safe_component(comp: str) -> str:
    low = comp.casefold()
    if (
        comp in ("", ".", "..")
        or low in _PRIVATE_TOKENS
        or not _SAFE_COMP_RE.match(comp)
    ):
        suffix = Path(comp).suffix
        if not _SAFE_EXT_RE.match(suffix):
            suffix = ""
        digest = hashlib.sha256(comp.encode("utf-8", errors="replace")).hexdigest()[:12]
        return f"c_{digest}{suffix}"
    return comp


def norm_vpath(raw_path: str, virtual_cwd: str = _DEFAULT_VCWD) -> str:
    """Lexically normalize a recorded path without touching the host filesystem."""
    p = (raw_path or "").replace("\\", "/").strip()
    if not p:
        return ""
    # Normalize Windows drive prefix (e.g. C:/foo -> /drive_c/foo) lexically.
    if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        p = f"/drive_{p[0].lower()}/{p[2:].lstrip('/')}"
    if not p.startswith("/"):
        base = (virtual_cwd or _DEFAULT_VCWD).replace("\\", "/").strip() or _DEFAULT_VCWD
        if len(base) >= 2 and base[1] == ":" and base[0].isalpha():
            base = f"/drive_{base[0].lower()}/{base[2:].lstrip('/')}"
        if not base.startswith("/"):
            base = "/" + base
        p = posixpath.join(base, p)
    norm = posixpath.normpath(p)
    if not norm.startswith("/"):
        norm = "/" + norm
    return norm


def extract_read_content(raw: str) -> tuple[str, bool]:
    """Extract clean file bytes from a Read tool result.

    Strips trailing Claude Code ``<system-reminder>`` blocks and consecutive
    1-based ``N→`` line gutters when all non-empty lines match ``1..N``.
    Returns ``(clean_content, had_gutter)``.
    """
    if not raw:
        return "", False
    text = _SYS_REMINDER_TAIL_RE.sub("", raw)
    if not text:
        return "", False
    trailing_nl = text.endswith("\n")
    lines = text.splitlines()
    if not lines:
        return text, False
    stripped: list[str] = []
    for idx, ln in enumerate(lines, 1):
        m = _READ_GUTTER_RE.match(ln)
        if not m or int(m.group(1)) != idx:
            return text, False
        stripped.append(m.group(2))
    out = "\n".join(stripped)
    if trailing_nl:
        out += "\n"
    return out, True


def _lex_command_stages(command: str) -> Optional[list[tuple[str, list[str]]]]:
    if not command or not isinstance(command, str):
        return None
    if any(bad in command for bad in ("$(", "`", "<<", "<(", ">(")):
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
        cur: list[str] = []
        sep = ";" if stages else ""
        for tok in tokens:
            if tok in ("&&", "||", ";", "|", "|&"):
                if cur:
                    stages.append((sep, cur))
                    cur = []
                sep = tok
            else:
                cur.append(tok)
        if cur:
            stages.append((sep, cur))
    return stages or None


def _strip_safe_stage(tokens: list[str]) -> Optional[list[str]]:
    i = 0
    while i < len(tokens) and (tokens[i] in ("env", "command") or _ASSIGN_RE.match(tokens[i])):
        i += 1
    out: list[str] = []
    while i < len(tokens):
        t = tokens[i]
        if t in ("2>&1", ">&2", "2>/dev/null"):
            i += 1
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


def parse_unranged_cat_target(command: str, virtual_cwd: str = _DEFAULT_VCWD) -> Optional[str]:
    """Return normalized virtual path for unranged single-file ``cat <file>``, else None."""
    stages = _lex_command_stages(command)
    if not stages:
        return None
    cur_cwd = norm_vpath(virtual_cwd or _DEFAULT_VCWD, _DEFAULT_VCWD)
    idx = 0
    while idx < len(stages) - 1:
        sep_next = stages[idx + 1][0]
        if sep_next not in ("&&", ";"):
            break
        cleaned = _strip_safe_stage(stages[idx][1])
        if not cleaned:
            return None
        head = cleaned[0]
        if head == "cd" and len(cleaned) == 2 and cleaned[1] != "-":
            cur_cwd = norm_vpath(cleaned[1], cur_cwd)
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
    if len(rem) != 1:
        return None
    cleaned = _strip_safe_stage(rem[0][1])
    if not cleaned or cleaned[0].rsplit("/", 1)[-1] != "cat":
        return None
    args = cleaned[1:]
    if args and args[0] == "--":
        args = args[1:]
    if len(args) != 1:
        return None
    target = args[0]
    if not target or target == "-" or target.startswith("-"):
        return None
    if any(ch in target for ch in _GLOB_CHARS) or target.startswith("/dev/"):
        return None
    return norm_vpath(target, cur_cwd)


def _extract_destructive_targets(command: str, virtual_cwd: str) -> tuple[list[str], bool]:
    """Return ``(targeted_vpaths, invalidate_all)`` for mutating Bash commands."""
    stages = _lex_command_stages(command)
    if not stages:
        return [], False
    cur_cwd = norm_vpath(virtual_cwd or _DEFAULT_VCWD, _DEFAULT_VCWD)
    targets: list[str] = []
    invalidate_all = False
    for _sep, stage in stages:
        if not stage:
            continue
        # File redirection targets (`> file`, `>> file`, `1> file`, `&> file`).
        i = 0
        while i < len(stage):
            tok = stage[i]
            if tok in (">", ">>", "1>", "1>>", "&>", "&>>") and i + 1 < len(stage):
                tgt = stage[i + 1]
                if tgt not in _SAFE_SINK_REDIRS and not tgt.startswith("/dev/"):
                    targets.append(norm_vpath(tgt, cur_cwd))
                i += 2
                continue
            i += 1
        cmd = stage[0].rsplit("/", 1)[-1].lower()
        if cmd == "cd" and len(stage) == 2 and stage[1] != "-":
            cur_cwd = norm_vpath(stage[1], cur_cwd)
            continue
        if cmd in _DESTRUCTIVE_CMDS:
            pos = [t for t in stage[1:] if not t.startswith("-") and not t.startswith((">", "<"))]
            for p in pos:
                if not any(ch in p for ch in _GLOB_CHARS):
                    targets.append(norm_vpath(p, cur_cwd))
        elif cmd in ("sed", "gsed") and any(
            a == "--in-place" or a.startswith(("--in-place=", "-i")) for a in stage[1:]
        ):
            pos = [t for t in stage[1:] if not t.startswith("-") and not t.startswith((">", "<"))]
            for p in pos[1:]:
                targets.append(norm_vpath(p, cur_cwd))
        elif cmd == "tee":
            pos = [t for t in stage[1:] if not t.startswith("-") and not t.startswith((">", "<"))]
            for p in pos:
                targets.append(norm_vpath(p, cur_cwd))
        elif cmd == "git":
            sub = next((t for t in stage[1:] if not t.startswith("-")), "")
            if sub in _GLOBAL_INVALIDATE_GIT_SUBS:
                invalidate_all = True
        elif cmd == "patch":
            invalidate_all = True
    return targets, invalidate_all


class ReplayVFS:
    """In-session virtual filesystem materialized strictly under ``vfs_root``."""

    def __init__(self, vfs_root: Path):
        self.root = vfs_root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._records: dict[str, VFSRecord] = {}
        self._clock_ns = _BASE_MTIME_NS

    def _next_mtime_ns(self) -> int:
        self._clock_ns += _MTIME_STEP_NS
        return self._clock_ns

    def map_vpath(self, raw_path: str, virtual_cwd: str = _DEFAULT_VCWD) -> tuple[str, Path]:
        vpath = norm_vpath(raw_path, virtual_cwd)
        parts = [_safe_component(c) for c in vpath.split("/") if c]
        if not parts:
            parts = ["work"]
        mapped = self.root.joinpath(*parts)
        if not mapped.is_relative_to(self.root):
            raise ValueError("vfs path escape")
        return vpath, mapped

    def ensure_cwd(self, virtual_cwd: str = "") -> Path:
        vcwd = virtual_cwd or _DEFAULT_VCWD
        _, mapped = self.map_vpath(vcwd, _DEFAULT_VCWD)
        mapped.mkdir(parents=True, exist_ok=True)
        return mapped

    def state_of(self, raw_path: str, virtual_cwd: str = _DEFAULT_VCWD) -> str:
        vpath = norm_vpath(raw_path, virtual_cwd)
        rec = self._records.get(vpath)
        return rec.state if rec is not None else STATE_ABSENT

    def record_of(self, raw_path: str, virtual_cwd: str = _DEFAULT_VCWD) -> Optional[VFSRecord]:
        vpath = norm_vpath(raw_path, virtual_cwd)
        return self._records.get(vpath)

    def _unlink_physical(self, vfs_path: Path) -> None:
        try:
            if vfs_path.exists() or vfs_path.is_symlink():
                vfs_path.unlink()
                _fsync_dir(vfs_path.parent)
        except OSError:
            pass

    def set_full(self, raw_path: str, content: str, virtual_cwd: str = _DEFAULT_VCWD) -> VFSRecord:
        """Transition ``vpath`` to ``KNOWN_FULL`` (idempotent if bytes match)."""
        vpath, vfs_path = self.map_vpath(raw_path, virtual_cwd)
        rec = self._records.get(vpath)
        if rec is not None and rec.state == STATE_KNOWN_FULL and rec.content == content and vfs_path.is_file():
            return rec
        gen = (rec.generation if rec is not None else 0) + 1
        mt = self._next_mtime_ns()
        _atomic_write_bytes(vfs_path, content.encode("utf-8", errors="replace"), mt)
        new_rec = VFSRecord(
            state=STATE_KNOWN_FULL,
            vpath=vpath,
            vfs_path=vfs_path,
            content=content,
            generation=gen,
            mtime_ns=mt,
        )
        self._records[vpath] = new_rec
        return new_rec

    def invalidate(self, raw_path: str, virtual_cwd: str = _DEFAULT_VCWD) -> VFSRecord:
        """Transition ``vpath`` to ``UNKNOWN`` and unlink physical file (fail closed)."""
        vpath, vfs_path = self.map_vpath(raw_path, virtual_cwd)
        rec = self._records.get(vpath)
        self._unlink_physical(vfs_path)
        gen = (rec.generation if rec is not None else 0) + 1
        new_rec = VFSRecord(
            state=STATE_UNKNOWN,
            vpath=vpath,
            vfs_path=vfs_path,
            content=None,
            generation=gen,
            mtime_ns=rec.mtime_ns if rec is not None else 0,
        )
        self._records[vpath] = new_rec
        return new_rec

    def invalidate_all(self) -> None:
        """Fail closed across all tracked files (e.g. opaque git reset / apply_patch)."""
        for vpath in list(self._records.keys()):
            if self._records[vpath].state == STATE_KNOWN_FULL:
                self.invalidate(vpath)

    def prepare_read(self, args: dict[str, Any], raw_result: str, is_error: bool, virtual_cwd: str = "") -> Optional[Path]:
        """Prepare VFS before PreToolUse(Read). Fail closed on partial/error reads."""
        raw_path = args.get("file_path") or args.get("notebook_path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        vpath, vfs_path = self.map_vpath(raw_path, virtual_cwd or _DEFAULT_VCWD)
        if is_error:
            return vfs_path
        offset = args.get("offset")
        limit = args.get("limit")
        is_ranged = (offset not in (None, 0, 1)) or (limit is not None and limit != 0)
        if is_ranged:
            # Never fabricate a full file from a ranged slice. If already KNOWN_FULL,
            # leave the existing full file intact; otherwise stay ABSENT/UNKNOWN.
            if self.state_of(vpath) == STATE_ABSENT:
                self.invalidate(vpath)
            return vfs_path
        clean, _had_gutter = extract_read_content(raw_result)
        self.set_full(vpath, clean)
        return vfs_path

    def apply_write(self, args: dict[str, Any], virtual_cwd: str = "") -> Optional[Path]:
        """Update VFS before PostToolUse(Write)."""
        raw_path = args.get("file_path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        vpath, vfs_path = self.map_vpath(raw_path, virtual_cwd or _DEFAULT_VCWD)
        content = args.get("content")
        if isinstance(content, str):
            self.set_full(vpath, content)
        else:
            self.invalidate(vpath)
        return vfs_path

    def apply_edit_call(self, args: dict[str, Any], virtual_cwd: str = "") -> Optional[Path]:
        """Apply unambiguous Edit to KNOWN_FULL file before PostToolUse(Edit); else fail closed."""
        raw_path = args.get("file_path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        vpath, vfs_path = self.map_vpath(raw_path, virtual_cwd or _DEFAULT_VCWD)
        rec = self._records.get(vpath)
        old_s = args.get("old_string")
        new_s = args.get("new_string")
        replace_all = bool(args.get("replace_all", False))
        if (
            rec is None
            or rec.state != STATE_KNOWN_FULL
            or rec.content is None
            or not isinstance(old_s, str)
            or not isinstance(new_s, str)
            or not old_s
        ):
            self.invalidate(vpath)
            return vfs_path
        cnt = rec.content.count(old_s)
        if (replace_all and cnt >= 1) or (not replace_all and cnt == 1):
            updated = rec.content.replace(old_s, new_s) if replace_all else rec.content.replace(old_s, new_s, 1)
            self.set_full(vpath, updated)
        else:
            self.invalidate(vpath)
        return vfs_path

    def apply_multiedit_call(self, args: dict[str, Any], virtual_cwd: str = "") -> Optional[Path]:
        """Apply sequential MultiEdit to KNOWN_FULL file; fail closed on any ambiguity."""
        raw_path = args.get("file_path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        vpath, vfs_path = self.map_vpath(raw_path, virtual_cwd or _DEFAULT_VCWD)
        rec = self._records.get(vpath)
        edits = args.get("edits")
        if rec is None or rec.state != STATE_KNOWN_FULL or rec.content is None or not isinstance(edits, list) or not edits:
            self.invalidate(vpath)
            return vfs_path
        cur = rec.content
        for item in edits:
            if not isinstance(item, dict):
                self.invalidate(vpath)
                return vfs_path
            old_s = item.get("old_string")
            new_s = item.get("new_string")
            replace_all = bool(item.get("replace_all", False))
            if not isinstance(old_s, str) or not isinstance(new_s, str) or not old_s:
                self.invalidate(vpath)
                return vfs_path
            cnt = cur.count(old_s)
            if (replace_all and cnt >= 1) or (not replace_all and cnt == 1):
                cur = cur.replace(old_s, new_s) if replace_all else cur.replace(old_s, new_s, 1)
            else:
                self.invalidate(vpath)
                return vfs_path
        self.set_full(vpath, cur)
        return vfs_path

    def observe_bash_post(
        self,
        command: str,
        raw_output: str,
        virtual_cwd: str = "",
        is_error: bool = False,
        runtime: str = "claude",
    ) -> None:
        """Update VFS from a completed Bash call (unranged cat or destructive invalidation)."""
        if is_error or not command:
            return
        vcwd = virtual_cwd or _DEFAULT_VCWD
        targets, inv_all = _extract_destructive_targets(command, vcwd)
        if inv_all:
            self.invalidate_all()
        for t in targets:
            if self.state_of(t) == STATE_KNOWN_FULL:
                self.invalidate(t)
        cat_target = parse_unranged_cat_target(command, vcwd)
        if not cat_target:
            return
        body = raw_output
        if runtime == "codex":
            m = _CODEX_WRAPPER_RE.match(body)
            if m:
                body = body[m.end():]
        if not body or body.startswith("cat: "):
            return
        self.set_full(cat_target, body)

    def rewrite_bash_command(self, command: str, virtual_cwd: str = "") -> str:
        """Map absolute path arguments in ``cd`` and read-like Bash stages into ``vfs_root``.

        Ensures hooks never stat real host paths: known files resolve to their
        sandboxed VFS path, and unknown files resolve to a non-existent path
        inside ``vfs_root`` (fail closed). Commands without absolute paths in
        ``cd`` or read-like stages pass through byte-for-byte unchanged.
        """
        if not command or "/" not in command:
            return command
        stages = _lex_command_stages(command)
        if not stages:
            return command
        vcwd = virtual_cwd or _DEFAULT_VCWD
        replacements: list[tuple[str, str]] = []
        seen_raw: set[str] = set()
        for _sep, stage in stages:
            if not stage:
                continue
            cleaned = _strip_safe_stage(stage) or stage
            if not cleaned:
                continue
            cmd = cleaned[0].rsplit("/", 1)[-1].lower()
            if cmd == "cd" and len(cleaned) == 2 and cleaned[1].startswith("/") and not cleaned[1].startswith("/dev/"):
                raw_tok = cleaned[1]
                if raw_tok not in seen_raw:
                    _, mapped = self.map_vpath(raw_tok, vcwd)
                    mapped.mkdir(parents=True, exist_ok=True)
                    replacements.append((raw_tok, str(mapped)))
                    seen_raw.add(raw_tok)
            elif cmd in _READ_PATH_CMDS:
                for tok in cleaned[1:]:
                    if (
                        tok.startswith("/")
                        and not tok.startswith("/dev/")
                        and not any(ch in tok for ch in _GLOB_CHARS)
                        and tok not in seen_raw
                    ):
                        _, mapped = self.map_vpath(tok, vcwd)
                        replacements.append((tok, str(mapped)))
                        seen_raw.add(tok)
        if not replacements:
            return command
        # Replace longest paths first on token boundaries so sub-paths don't collide.
        out = command
        for old_p, new_p in sorted(replacements, key=lambda kv: -len(kv[0])):
            quoted_new = shlex.quote(new_p) if any(c in new_p for c in " \t'\"\\") else new_p
            pattern = re.compile(
                r"(?<![A-Za-z0-9_./-])" + re.escape(old_p) + r"(?![A-Za-z0-9_./-])"
            )
            out = pattern.sub(lambda _m, rep=quoted_new: rep, out)
        return out
