#!/usr/bin/env python3
"""Single-pass session observer for scripts/oracle_savings_hunt.py (Sections 1-3).

Measures, strictly in-memory and aggregates-only:
  1. Disjoint decomposition of carried cache_read (breaking the legacy UNKNOWN
     residual into assistant_text, user_text, hook_injected_and_reminders,
     attachments, images, compaction_summaries, serialized_envelopes, and other).
  2. Token Optimizer's OWN context footprint: every hook-injected block priced
     by arrival + carry, exact repeats within epoch, and never-acted-on rates.
  3. Large tool results (> 2,000 tokens): turns carried, exact identifier and
     substring reuse in later turns, never-referenced archive-and-pointer
     ceiling, and post-last-use stale tail carry.

Compatible with Python 3.9 and isolated stdlib-only invocation (`python3 -I -S -B`).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_parse as _parse
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_workload_billing as _billing
    import oracle_workload_parse as _parse
    import oracle_workload_session as _sess

LARGE_RESULT_MIN_TOKENS = 2000
POINTER_OVERHEAD_TOKENS = 60
DEFAULT_IMAGE_TOKENS = 1600
DEFAULT_DOCUMENT_TOKENS = 1500
_ENVELOPE_BASE_TOKENS = 6

MULT_FRESH = 1.0
MULT_READ = 0.1
MULT_WRITE_5M = 1.25
MULT_WRITE_1H = 2.0
MULT_OUTPUT = 5.0

CLOSED_TOOL_NAMES: frozenset[str] = frozenset({
    "Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit",
    "Grep", "Glob", "Agent", "Task", "TaskCreate", "TaskUpdate",
    "ToolSearch", "AskUserQuestion", "ScheduleWakeup", "Skill",
    "ListAgents", "WebFetch", "WebSearch", "PowerShell", "mcp",
    "wait", "other",
})

ALL_COMPONENT_BUCKETS: tuple[str, ...] = (
    "tool_results", "tool_calls", "schemas", "thinking", "inherited_history",
    "assistant_text", "user_text", "hook_injected_and_reminders", "attachments",
    "images", "compaction_summaries", "serialized_envelopes", "other",
)

DIRECT_BUCKETS: tuple[str, ...] = (
    "tool_results", "tool_calls", "schemas", "thinking", "assistant_text",
    "user_text", "hook_injected_and_reminders", "attachments", "images",
    "compaction_summaries", "serialized_envelopes",
)

LEGACY_FIVE_BUCKETS: tuple[str, ...] = ("tool_results", "tool_calls", "schemas", "thinking")

HOOK_REMINDER_SUBPARTS: tuple[str, ...] = (
    "hook_additional_context", "system_reminders", "meta_and_command_tags", "codex_injected_instructions",
)

ATTACHMENT_SUBPARTS: tuple[str, ...] = (
    "nested_memory", "file_and_ide", "diagnostics_and_plan", "todo_and_task", "async_hook_and_mcp", "other_attachment",
)

TO_INJECTION_KINDS: tuple[str, ...] = (
    "checkpoint_restore", "codemap_hint", "continuity_hint", "read_cache_nudge",
    "thrash_nudge", "verbosity_nudge", "quality_or_compact_nudge", "archive_pointer", "other_to_injection",
)

LARGE_SIZE_BANDS: tuple[tuple[str, int, Optional[int]], ...] = (
    ("2k_to_4k", 2001, 4001), ("4k_to_8k", 4001, 8001),
    ("8k_to_16k", 8001, 16001), ("16k_plus", 16001, None),
)

CARRY_DURATION_BANDS: tuple[tuple[str, int, Optional[int]], ...] = (
    ("0_turns", 0, 1), ("1_to_5_turns", 1, 6), ("6_to_20_turns", 6, 21),
    ("21_to_50_turns", 21, 51), ("51_plus_turns", 51, None),
)

_SCHEMA_ATTACHMENT_FIELDS: dict[str, str] = {
    "skill_listing": "content", "deferred_tools_delta": "addedLines",
    "mcp_instructions_delta": "addedBlocks", "agent_listing_delta": "addedLines",
}

_HOOK_ATTACHMENT_TYPES: frozenset[str] = frozenset({
    "hook_additional_context", "hook_blocking_error", "hook_non_blocking_error", "hook_success",
})

_TO_MARKER_SIGNALS: tuple[str, ...] = (
    "[token optimizer", "[read cache]", "[tool archive]", "[codemap]",
    "[checkpoint]", "[compaction]", "[thrash", "[full result archived",
    "[bash_compress]", "[large_output_policy:", "measure.py expand",
    "cold-resume lean", "periphery skeletons for", "already read this session",
)

_META_TAG_RE = re.compile(
    r"<(?:command-name|command-message|command-args|local-command-stdout|"
    r"local-command-stderr|local-command-caveat|task-notification|"
    r"available-deferred-tools|fast_mode_info)>[\s\S]*?"
    r"</(?:command-name|command-message|command-args|local-command-stdout|"
    r"local-command-stderr|local-command-caveat|task-notification|"
    r"available-deferred-tools|fast_mode_info)>",
    re.IGNORECASE,
)

_CODEX_INJECTED_EXTENDED: tuple[str, ...] = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<user_instructions>",
    "<INSTRUCTIONS>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<skills_instructions>",
)

_CONTINUATION_PREFIX = "this session is being continued from a previous conversation"
_CODEX_WRAPPER_RE = _parse._CODEX_WRAPPER_RE
_ARCHIVE_FOOTER_RE = re.compile(
    r"\[(?:Full result archived|bash_compress|large_output_policy:)[^\]]*\]",
    re.IGNORECASE,
)
_EXPAND_CMD_RE = re.compile(r"\bmeasure\.py\s+(?:--runtime\s+\S+\s+)?expand\s+([A-Za-z0-9_-]+)")
_IDENT_RE = re.compile(
    r"\b(?:[A-Za-z_][A-Za-z0-9_]{5,48}|[A-Za-z0-9_-]+\.(?:py|ts|tsx|js|jsx|rs|go|json|md|yaml|yml|toml|sh|sql|css|html)|"
    r"(?:TS|E|ERR)[0-9]{3,6}|[0-9a-f]{10,40})\b"
)
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,10}")
_STOP_IDENTS: frozenset[str] = frozenset({
    "return", "import", "string", "number", "object", "boolean", "default",
    "function", "module", "python", "result", "output", "status", "message",
    "content", "system", "prompt", "context", "command", "stdout", "stderr",
    "length", "values", "params", "config", "options", "format", "errors",
    "warning", "passed", "failed", "assert", "expect", "should", "before",
    "after", "between", "within", "through", "without", "because", "already",
    "change", "changes", "update", "updated", "create", "created", "delete",
    "deleted", "remove", "removed", "search", "replace", "script", "scripts",
    "session", "request", "response", "header", "footer", "normal", "source",
    "target", "client", "server", "public", "private", "static", "global",
    "always", "never", "either", "neither", "though", "around", "follow",
    "following", "current", "existing", "standard", "example", "details",
    "summary", "report", "section", "version", "readme", "license",
})


def parse_ts_seconds(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def safe_closed_tool(name: str) -> str:
    st = _parse.safe_tool_name(name)
    return st if st in CLOSED_TOOL_NAMES else "other"


def _estimate_image_block_tokens(blk: dict[str, Any]) -> int:
    btype = str(blk.get("type") or "").lower()
    if btype == "document":
        return DEFAULT_DOCUMENT_TOKENS
    w = blk.get("width")
    h = blk.get("height")
    src = blk.get("source") if isinstance(blk.get("source"), dict) else {}
    if not (isinstance(w, (int, float)) and isinstance(h, (int, float))):
        w = src.get("width")
        h = src.get("height")
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
        return min(DEFAULT_IMAGE_TOKENS, max(85, int(math.ceil((float(w) * float(h)) / 750.0))))
    return DEFAULT_IMAGE_TOKENS


def _is_media_block(blk: Any) -> bool:
    if not isinstance(blk, dict):
        return False
    btype = str(blk.get("type") or "").lower()
    return btype in ("image", "image_url", "input_image", "document")


def _split_tool_result_media_and_text(result: Any) -> tuple[str, int, int]:
    """Separate text from image/document blocks so base64 payloads never inflate text tokens."""
    if isinstance(result, str):
        return result, 0, 0
    if isinstance(result, list):
        text_parts: list[str] = []
        img_tokens = 0
        img_count = 0
        for blk in result:
            if _is_media_block(blk):
                img_tokens += _estimate_image_block_tokens(blk)
                img_count += 1
            else:
                text_parts.append(_replay.render(blk))
        return "\n".join(text_parts), img_tokens, img_count
    if isinstance(result, dict):
        if _is_media_block(result):
            return "", _estimate_image_block_tokens(result), 1
        return _replay.render(result), 0, 0
    return _replay.render(result), 0, 0


def _classify_attachment_subpart(atype: str) -> str:
    low = (atype or "").lower()
    if "memory" in low or "claude_md" in low or "agents_md" in low or "instruction" in low:
        return "nested_memory"
    if any(k in low for k in ("file", "ide_", "selection", "opened", "edited", "changed_files", "at_mention")):
        return "file_and_ide"
    if any(k in low for k in ("diagnostic", "plan", "lint", "error")):
        return "diagnostics_and_plan"
    if any(k in low for k in ("todo", "task", "queued")):
        return "todo_and_task"
    if any(k in low for k in ("async_hook", "mcp", "resource", "hook")):
        return "async_hook_and_mcp"
    return "other_attachment"


def _is_to_injected(text: str) -> bool:
    low = text.lstrip().lower()
    return any(sig in low for sig in _TO_MARKER_SIGNALS)


def _classify_to_kind(text: str, source: str = "") -> str:
    low = text.lower()
    if "cold-resume lean" in low or "checkpoint" in low or "restored state" in low:
        return "checkpoint_restore"
    if "[codemap]" in low or "codemap" in low:
        return "codemap_hint"
    if "prior session" in low or "continuity" in low or "previous session" in low:
        return "continuity_hint"
    if any(k in low for k in ("[read cache]", "already read this session", "periphery skeletons", "delta_read", "unchanged (already read")):
        return "read_cache_nudge"
    if any(k in low for k in ("[thrash", "ran ", "identical output", "burn streak", "same command")):
        return "thrash_nudge"
    if "verbosity" in low or "be concise" in low or "concise output" in low:
        return "verbosity_nudge"
    if any(k in low for k in ("quality dropped", "consider /compact", "/compact", "context is growing large", "cache went cold")):
        return "quality_or_compact_nudge"
    if source == "tool_result_footer" or "[full result archived" in low or "measure.py expand" in low:
        return "archive_pointer"
    return "other_to_injection"


def extract_distinctive_markers(text: str, max_idents: int = 80, max_chunks: int = 36) -> tuple[frozenset[str], tuple[str, ...]]:
    """Extract distinctive identifiers and 24-char verbatim line chunks for reuse detection."""
    if not text:
        return frozenset(), ()
    counts: Counter = Counter()
    for m in _IDENT_RE.finditer(text):
        tok = m.group(0)
        low = tok.lower()
        if low in _STOP_IDENTS or len(tok) < 6:
            continue
        # Favor structured symbols: underscore, camelCase, dot, digits, or length >= 9.
        has_struct = ("_" in tok or "." in tok or any(c.isdigit() for c in tok)
                      or (any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok)))
        if has_struct or len(tok) >= 9:
            counts[tok] += 1
    # Prioritize rarer (more specific) identifiers, bounded deterministically.
    ranked = sorted(counts.items(), key=lambda kv: (kv[1], -len(kv[0]), kv[0]))
    idents = frozenset(k for k, _ in ranked[:max_idents])

    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) >= 28]
    chunks: list[str] = []
    if lines and max_chunks > 0:
        step = max(1, len(lines) // max_chunks)
        seen_c: set[str] = set()
        for ln in lines[::step]:
            chunk = ln[:28]
            if chunk not in seen_c and len(set(chunk)) >= 8:
                seen_c.add(chunk)
                chunks.append(chunk)
                if len(chunks) >= max_chunks:
                    break
    return idents, tuple(chunks)


def extract_file_paths_hashed(text: str) -> set[str]:
    """Return privacy-safe hashed file paths mentioned in text (never stores raw paths)."""
    out: set[str] = set()
    for m in _PATH_TOKEN_RE.finditer(text or ""):
        out.add(sha16(m.group(0).lower()))
    return out


@dataclass
class HookInjectionEvent:
    req_index_before: int
    epoch_full: int
    is_to_own: bool
    kind: str
    source: str
    tokens: int
    text_hash: str
    is_repeat_in_epoch: bool
    hint_idents: frozenset[str] = field(default_factory=frozenset)
    hint_paths: frozenset[str] = field(default_factory=frozenset)
    expand_key: Optional[str] = None
    acted_on: bool = False


@dataclass
class LargeToolResultEvent:
    call_index: int
    arrival_req_idx: int
    epoch_full: int
    tool: str
    tokens: int
    chars: int
    idents: frozenset[str]
    chunks: tuple[str, ...]
    first_ref_offset: Optional[int] = None
    last_ref_offset: Optional[int] = None
    turns_carried: int = 0
    arrival_mult: float = MULT_WRITE_1H
    carry_mults: list[float] = field(default_factory=list)


@dataclass
class TurnTrace:
    req_index: int
    epoch_full: int
    timestamp_s: Optional[float]
    cwd_hash: str
    cwd_root_hash: str
    is_fresh_user_turn: bool
    has_compact_after: bool
    has_clear_cmd: bool
    assistant_out_tokens: int
    searchable_text: str
    file_path_hashes: set[str] = field(default_factory=set)
    topic_ident_hashes: set[str] = field(default_factory=set)
    bash_commands: list[str] = field(default_factory=list)
    expand_keys: set[str] = field(default_factory=set)
    read_paths: set[str] = field(default_factory=set)


@dataclass
class HuntRequestSnapshot:
    req_index: int
    runtime: str
    epoch_full: int
    epoch_any: int
    timestamp_s: Optional[float]
    has_usage: bool
    full_input: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    fresh_input: int
    output: int
    prefix_tokens: int
    cwd_hash: str
    cwd_root_hash: str
    model_hash: str
    is_fresh_user_turn: bool
    direct_buckets: dict[str, int]
    hook_subparts: dict[str, int]
    attachment_subparts: dict[str, int]


def _cwd_root_hash(cwd: str) -> str:
    norm = _parse.norm_path(cwd)
    if not norm:
        return sha16("unknown_root")
    parts = [p for p in norm.split("/") if p]
    # Use up to 4 leading components (e.g. /Users/u/work/repo) as project root proxy.
    root = "/".join(parts[:4]) if len(parts) >= 4 else "/".join(parts)
    return sha16("root:" + root.lower())


class HuntSessionObserver:
    """Single-pass observer attached to oracle_workload_session.parse_session."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path_is_subagent = path.parent.name == "subagents" or path.stem.startswith("agent-")
        self.is_subagent = self.path_is_subagent
        self.snapshots: dict[int, HuntRequestSnapshot] = {}
        self.turn_traces: dict[int, TurnTrace] = {}
        self.injections: list[HookInjectionEvent] = []
        self.large_results: list[LargeToolResultEvent] = []
        self.ui_only_system_messages: int = 0
        self.opaque_blocks_total: int = 0
        self.opaque_bytes_total: int = 0
        self.image_blocks_total: int = 0
        self.first_user_prompt: str = ""
        self.prefix_pieces_ordered: list[str] = []

        self.carried: dict[str, int] = {k: 0 for k in DIRECT_BUCKETS}
        self.hook_sub: dict[str, int] = {k: 0 for k in HOOK_REMINDER_SUBPARTS}
        self.att_sub: dict[str, int] = {k: 0 for k in ATTACHMENT_SUBPARTS}
        self._schema_hashes: set[str] = set()
        self._epoch_inj_hashes: set[str] = set()
        self._epoch_full: int = 0
        self._last_ts: Optional[float] = None
        self._cwd_hash: str = sha16("unknown_cwd")
        self._cwd_root_hash: str = sha16("unknown_root")
        self._pending_fresh_user: bool = False
        self._pending_clear_cmd: bool = False
        self._pending_summary_tok: int = 0
        self._pending_summary_env: int = 0
        self._deferred_req_id: Optional[str] = None
        self._deferred_delta: dict[str, int] = {k: 0 for k in DIRECT_BUCKETS}
        self._cur_req_idx: int = -1
        self._cur_turn_chunks: list[str] = []
        self._cur_turn_paths: set[str] = set()
        self._cur_turn_idents: set[str] = set()
        self._cur_turn_bash: list[str] = []
        self._cur_turn_expands: set[str] = set()
        self._cur_turn_reads: set[str] = set()
        self._next_call_idx: int = 0

    def _flush_deferred(self) -> None:
        if self._deferred_req_id is not None:
            for k, v in self._deferred_delta.items():
                if v:
                    self.carried[k] += v
                    self._deferred_delta[k] = 0
            self._deferred_req_id = None

    def _add_schema(self, text: str) -> None:
        norm = text.strip()
        if not norm:
            return
        h = sha16(norm)
        if h in self._schema_hashes:
            return
        self._schema_hashes.add(h)
        self.carried["schemas"] += _replay.estimate(text)
        if len(self.prefix_pieces_ordered) < 32:
            self.prefix_pieces_ordered.append(norm)

    def _record_injection(self, text: str, subpart: str, source: str) -> None:
        norm = text.strip()
        if not norm:
            return
        tok = _replay.estimate(norm)
        if tok <= 0:
            return
        if source != "tool_result_footer":
            self.carried["hook_injected_and_reminders"] += tok
            if subpart in self.hook_sub:
                self.hook_sub[subpart] += tok
        h = sha16(norm)
        is_rep = h in self._epoch_inj_hashes
        self._epoch_inj_hashes.add(h)
        is_to = _is_to_injected(norm)
        kind = _classify_to_kind(norm, source=source) if is_to else "other_to_injection"
        exp_m = _EXPAND_CMD_RE.search(norm)
        idents, _ = extract_distinctive_markers(norm, max_idents=24, max_chunks=0)
        paths = frozenset(extract_file_paths_hashed(norm))
        self.injections.append(HookInjectionEvent(
            req_index_before=self._cur_req_idx + 1,
            epoch_full=self._epoch_full,
            is_to_own=is_to,
            kind=kind,
            source=source,
            tokens=tok,
            text_hash=h,
            is_repeat_in_epoch=is_rep,
            hint_idents=idents,
            hint_paths=paths,
            expand_key=exp_m.group(1) if exp_m else None,
        ))

    def _record_opaque(self, raw_data: Any) -> None:
        if isinstance(raw_data, str):
            nbytes = len(raw_data.encode("utf-8", errors="replace"))
        elif isinstance(raw_data, (bytes, bytearray)):
            nbytes = len(raw_data)
        else:
            nbytes = len(json.dumps(raw_data, ensure_ascii=False, default=str).encode("utf-8", errors="replace"))
        self.opaque_blocks_total += 1
        self.opaque_bytes_total += nbytes

    def _reset_epoch(self) -> None:
        for k in DIRECT_BUCKETS:
            if k != "schemas":
                self.carried[k] = 0
                self._deferred_delta[k] = 0
        for k in HOOK_REMINDER_SUBPARTS:
            self.hook_sub[k] = 0
        for k in ATTACHMENT_SUBPARTS:
            self.att_sub[k] = 0
        self._epoch_inj_hashes.clear()
        self._deferred_req_id = None

    def on_boundary(self, btype: str, epoch_full: int, epoch_any: int) -> None:
        if btype == "full_compaction":
            self._epoch_full = epoch_full
            if self._cur_req_idx in self.turn_traces:
                self.turn_traces[self._cur_req_idx].has_compact_after = True
            self._reset_epoch()
            if self._pending_summary_tok > 0:
                self.carried["compaction_summaries"] += self._pending_summary_tok
                self.carried["serialized_envelopes"] += self._pending_summary_env
                self._pending_summary_tok = 0
                self._pending_summary_env = 0

    def _ingest_turn_text(self, text: str, *, same_asst_req: bool = False) -> None:
        if not text:
            return
        self._cur_turn_chunks.append(text)
        paths = extract_file_paths_hashed(text)
        self._cur_turn_paths.update(paths)
        idents, _ = extract_distinctive_markers(text, max_idents=20, max_chunks=0)
        ident_hashes = {sha16(ident.lower()) for ident in idents}
        self._cur_turn_idents.update(ident_hashes)
        if same_asst_req and self._cur_req_idx in self.turn_traces:
            tr = self.turn_traces[self._cur_req_idx]
            tr.searchable_text = (tr.searchable_text + "\n" + text) if tr.searchable_text else text
            tr.file_path_hashes.update(paths)
            tr.topic_ident_hashes.update(ident_hashes)

    def _process_user_text(self, raw_text: str, is_meta: bool) -> None:
        if not raw_text:
            return
        if raw_text.strip().startswith("/clear"):
            self._pending_clear_cmd = True
        if is_meta:
            self._record_injection(raw_text, "meta_and_command_tags", "user_meta")
            self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
            return
        # Extract embedded <system-reminder> and host command/task tags cleanly.
        rem_matches = _parse._SYS_REMINDER_ANY_RE.findall(raw_text)
        for rm in rem_matches:
            self._record_injection(rm, "system_reminders", "user_system_reminder")
        without_rem = _parse._SYS_REMINDER_ANY_RE.sub("", raw_text)
        meta_matches = _META_TAG_RE.findall(without_rem)
        for mm in meta_matches:
            self._record_injection(mm, "meta_and_command_tags", "user_meta_tag")
        clean = _META_TAG_RE.sub("", without_rem).strip()
        if not clean:
            return
        if clean.lower().startswith(_CONTINUATION_PREFIX):
            tok = _replay.estimate(clean)
            self._pending_summary_tok = tok
            self._pending_summary_env = _ENVELOPE_BASE_TOKENS
            self.carried["compaction_summaries"] += tok
            self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
            return
        if not self.first_user_prompt:
            self.first_user_prompt = clean
        self._pending_fresh_user = True
        self.carried["user_text"] += _replay.estimate(clean)
        self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
        self._ingest_turn_text(clean)

    def on_row(self, row: dict[str, Any], raw_line: str, line_no: int, session_cwd: str) -> None:
        self._pending_summary_tok = 0
        self._pending_summary_env = 0
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else None
        for src in (row, payload):
            if not src:
                continue
            for key in ("timestamp", "ts", "created_at"):
                ts = parse_ts_seconds(src.get(key))
                if ts is not None:
                    self._last_ts = ts
                    break
        if session_cwd:
            self._cwd_hash = sha16("cwd:" + _parse.norm_path(session_cwd).lower())
            self._cwd_root_hash = _cwd_root_hash(session_cwd)
        if row.get("isSidechain") is True or row.get("is_sidechain") is True or row.get("agentId"):
            self.is_subagent = True

        rtype = row.get("type")
        cur_asst_req_id: Optional[str] = None
        if rtype == "assistant":
            msg_tmp = row.get("message") if isinstance(row.get("message"), dict) else {}
            rid = row.get("requestId") or msg_tmp.get("id")
            cur_asst_req_id = rid if isinstance(rid, str) and rid else f"__line_{line_no}"
        if cur_asst_req_id != self._deferred_req_id:
            self._flush_deferred()

        # 1. Attachments (schemas vs hook_additional_context vs UI-only vs other attachments).
        if rtype == "attachment" and isinstance(row.get("attachment"), dict):
            a = row["attachment"]
            atype = str(a.get("type") or "")
            if atype in _SCHEMA_ATTACHMENT_FIELDS:
                self._add_schema(_replay.render(a.get(_SCHEMA_ATTACHMENT_FIELDS[atype], "")))
                if atype == "deferred_tools_delta":
                    for item in a.get("surfacedDefinitions") or []:
                        if isinstance(item, dict) and item.get("definition"):
                            self._add_schema(_replay.render(item["definition"]))
            elif atype == "instructions":
                for item in a.get("files") or []:
                    if isinstance(item, dict) and item.get("content"):
                        self._add_schema(_replay.render(item["content"]))
            elif atype == "hook_system_message":
                self.ui_only_system_messages += 1
            elif atype in _HOOK_ATTACHMENT_TYPES or a.get("hookEvent"):
                txt = _replay.render(a.get("content") or a.get("message") or a.get("output") or "")
                if txt.strip():
                    if a.get("hookEvent") == "SessionStart" and not _is_to_injected(txt):
                        self._add_schema(txt)
                    else:
                        self._record_injection(txt, "hook_additional_context", atype or "hook_attachment")
            else:
                # Non-schema, non-hook attachment (previously fell into UNKNOWN!).
                body = a.get("content") or a.get("text") or a.get("files") or a.get("diagnostics") or a
                txt = _replay.render(body)
                if txt.strip():
                    tok = _replay.estimate(txt)
                    sub = _classify_attachment_subpart(atype)
                    self.carried["attachments"] += tok
                    self.att_sub[sub] += tok
                    self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
            return

        # 2. System init & Codex metadata schemas.
        if rtype == "system" and row.get("subtype") == "init":
            for fld in ("system", "system_prompt", "tools"):
                if row.get(fld):
                    self._add_schema(_replay.render(row[fld]))
        elif rtype in ("session_meta", "turn_context") and payload:
            for fld in ("base_instructions", "developer_instructions", "tools"):
                if payload.get(fld):
                    self._add_schema(_replay.render(payload[fld]))
        if rtype in ("assistant", "user", "session_meta") and isinstance(row.get("tools"), list) and row["tools"]:
            self._add_schema(_replay.render(row["tools"]))
        if rtype != "system" and isinstance(row.get("system"), (str, list)) and row["system"]:
            self._add_schema(_replay.render(row["system"]))

        # 3. Compaction summaries.
        if rtype == "compacted":
            if payload:
                summary_txt = _replay.render(
                    payload.get("summary") or payload.get("replacement_history")
                    or payload.get("message") or payload.get("content") or ""
                )
                if summary_txt.strip():
                    tok = _replay.estimate(summary_txt)
                    self._pending_summary_tok = tok
                    self._pending_summary_env = _ENVELOPE_BASE_TOKENS
                    self.carried["compaction_summaries"] += tok
                    self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
            return
        if row.get("isCompactSummary") is True and rtype != "system" and isinstance(row.get("message"), dict):
            summary_txt = _replay.render(row["message"].get("content", ""))
            if summary_txt.strip():
                tok = _replay.estimate(summary_txt)
                self._pending_summary_tok = tok
                self._pending_summary_env = _ENVELOPE_BASE_TOKENS
                self.carried["compaction_summaries"] += tok
                self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
            return

        # 4. Claude user messages (text, meta, reminders, images).
        if rtype == "user" and isinstance(row.get("message"), dict):
            is_meta = bool(row.get("isMeta"))
            ucontent = row["message"].get("content")
            if isinstance(ucontent, str):
                self._process_user_text(ucontent, is_meta)
            elif isinstance(ucontent, list):
                for blk in ucontent:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text":
                        self._process_user_text(str(blk.get("text") or ""), is_meta)
                    elif _is_media_block(blk):
                        img_tok = _estimate_image_block_tokens(blk)
                        self.carried["images"] += img_tok
                        self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                        self.image_blocks_total += 1
            return

        # 5. Claude assistant messages (deferred so req k output enters req k+1 carry).
        if rtype == "assistant" and isinstance(row.get("message"), dict):
            same_req = (cur_asst_req_id == self._deferred_req_id)
            self._deferred_req_id = cur_asst_req_id
            acontent = row["message"].get("content")
            if isinstance(acontent, str) and acontent:
                self._deferred_delta["assistant_text"] += _replay.estimate(acontent)
                self._deferred_delta["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                self._ingest_turn_text(acontent, same_asst_req=same_req)
            elif isinstance(acontent, list):
                for blk in acontent:
                    if not isinstance(blk, dict):
                        continue
                    bkind = blk.get("type")
                    if bkind == "text" and isinstance(blk.get("text"), str):
                        self._deferred_delta["assistant_text"] += _replay.estimate(blk["text"])
                        self._deferred_delta["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                        self._ingest_turn_text(blk["text"], same_asst_req=same_req)
                    elif bkind == "thinking":
                        t_txt = blk.get("thinking") if isinstance(blk.get("thinking"), str) else blk.get("text")
                        if isinstance(t_txt, str) and t_txt:
                            self._deferred_delta["thinking"] += _replay.estimate(t_txt)
                            self._deferred_delta["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                            self._ingest_turn_text(t_txt, same_asst_req=same_req)
                    elif bkind == "redacted_thinking":
                        self._record_opaque(blk.get("data") or "")
                        self._deferred_delta["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                    elif bkind == "tool_use":
                        name = str(blk.get("name") or "")
                        tid = str(blk.get("id") or "")
                        inp_txt = _replay.render(blk.get("input", {}))
                        self._deferred_delta["tool_calls"] += _replay.estimate(inp_txt)
                        self._deferred_delta["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS + (len(name) + len(tid)) // 16
                        self._ingest_turn_text(inp_txt, same_asst_req=same_req)
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                        if name == "Bash" and isinstance(inp.get("command"), str):
                            cmd = inp["command"]
                            self._cur_turn_bash.append(cmd)
                            em = _EXPAND_CMD_RE.search(cmd)
                            if em:
                                self._cur_turn_expands.add(em.group(1))
                        elif name == "Read" and isinstance(inp.get("file_path"), str):
                            self._cur_turn_reads.add(sha16(inp["file_path"].lower()))
            return

        # 6. Codex response_item rows.
        if rtype == "response_item" and payload:
            ptype = payload.get("type")
            if ptype == "reasoning":
                summary_items = payload.get("summary")
                if isinstance(summary_items, list):
                    for sblk in summary_items:
                        txt = _replay.render(sblk)
                        if txt.strip():
                            self.carried["thinking"] += _replay.estimate(txt)
                            self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                            self._ingest_turn_text(txt)
                elif isinstance(summary_items, str) and summary_items.strip():
                    self.carried["thinking"] += _replay.estimate(summary_items)
                    self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                    self._ingest_turn_text(summary_items)
                if payload.get("content"):
                    txt = _replay.render(payload["content"])
                    if txt.strip():
                        self.carried["thinking"] += _replay.estimate(txt)
                        self._ingest_turn_text(txt)
                if payload.get("encrypted_content"):
                    self._record_opaque(payload["encrypted_content"])
                    self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
            elif ptype == "message":
                role = payload.get("role")
                raw_content = payload.get("content", "")
                if isinstance(raw_content, list):
                    txt_parts: list[str] = []
                    for blk in raw_content:
                        if _is_media_block(blk):
                            self.carried["images"] += _estimate_image_block_tokens(blk)
                            self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                            self.image_blocks_total += 1
                        else:
                            txt_parts.append(_replay.render(blk))
                    txt = "\n".join(txt_parts)
                else:
                    txt = _replay.render(raw_content)
                if role in ("developer", "system"):
                    self._add_schema(txt)
                    self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                elif role == "assistant":
                    self.carried["assistant_text"] += _replay.estimate(txt)
                    self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                    self._ingest_turn_text(txt)
                elif role == "user":
                    stripped = txt.strip()
                    if stripped.startswith(_CODEX_INJECTED_EXTENDED):
                        self._record_injection(stripped, "codex_injected_instructions", "codex_user_injected")
                        self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                    elif stripped:
                        if not self.first_user_prompt:
                            self.first_user_prompt = stripped
                        self._pending_fresh_user = True
                        self.carried["user_text"] += _replay.estimate(txt)
                        self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS
                        self._ingest_turn_text(stripped)
            elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                name = str(payload.get("name") or ptype)
                cid = str(payload.get("call_id") or payload.get("id") or "")
                arg_txt = _replay.render(payload.get("arguments") or payload.get("input") or payload.get("action") or "")
                self.carried["tool_calls"] += _replay.estimate(arg_txt)
                self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS + (len(name) + len(cid)) // 16
                self._ingest_turn_text(arg_txt)
                em = _EXPAND_CMD_RE.search(arg_txt)
                if em:
                    self._cur_turn_expands.add(em.group(1))

    def on_tool_result(
        self,
        host: str,
        key: str,
        call: Any,
        raw: str,
        rec_call: Any,
        batch_id: int,
        row: dict[str, Any],
    ) -> None:
        text_only, img_tok, img_cnt = _split_tool_result_media_and_text(call.result)
        if img_tok > 0:
            self.carried["images"] += img_tok
            self.image_blocks_total += img_cnt
        clean_res, rem_res = _parse.strip_system_reminder(text_only)
        wrapper_tok = 0
        m_wrap = _CODEX_WRAPPER_RE.match(clean_res)
        if m_wrap:
            wrapper_tok = _replay.estimate(m_wrap.group(0))
            body_res = clean_res[m_wrap.end():]
        else:
            body_res = clean_res
        body_tok = _replay.estimate(body_res)
        self.carried["tool_results"] += body_tok
        self.carried["serialized_envelopes"] += _ENVELOPE_BASE_TOKENS + (len(key) // 16) + wrapper_tok
        if rem_res:
            for match in _parse._SYS_REMINDER_ANY_RE.findall(rem_res):
                self._record_injection(match, "system_reminders", "tool_result_reminder")
        # Track inline Token Optimizer archive pointers / footers embedded inside tool results.
        for fm in _ARCHIVE_FOOTER_RE.findall(body_res):
            self._record_injection(fm, "hook_additional_context", "tool_result_footer")

        self._next_call_idx += 1
        if body_tok > LARGE_RESULT_MIN_TOKENS:
            idents, chunks = extract_distinctive_markers(body_res)
            self.large_results.append(LargeToolResultEvent(
                call_index=self._next_call_idx,
                arrival_req_idx=self._cur_req_idx + 1,
                epoch_full=self._epoch_full,
                tool=safe_closed_tool(call.name),
                tokens=body_tok,
                chars=len(body_res),
                idents=idents,
                chunks=chunks,
            ))

    def on_request_created(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self._cur_req_idx = rec.req_index
        self._epoch_full = rec.epoch_full
        self.snapshots[rec.req_index] = HuntRequestSnapshot(
            req_index=rec.req_index,
            runtime=rec.runtime,
            epoch_full=rec.epoch_full,
            epoch_any=rec.epoch_any,
            timestamp_s=self._last_ts,
            has_usage=rec.has_usage,
            full_input=rec.full_input,
            cache_read=rec.cache_read,
            cache_write_5m=rec.cache_write_5m,
            cache_write_1h=rec.cache_write_1h,
            fresh_input=rec.fresh_input,
            output=rec.output,
            prefix_tokens=rec.prefix_tokens,
            cwd_hash=self._cwd_hash,
            cwd_root_hash=self._cwd_root_hash,
            model_hash=sha16("model:" + (rec.raw_model or rec.safe_model or "unknown")),
            is_fresh_user_turn=self._pending_fresh_user,
            direct_buckets=dict(self.carried),
            hook_subparts=dict(self.hook_sub),
            attachment_subparts=dict(self.att_sub),
        )
        self.turn_traces[rec.req_index] = TurnTrace(
            req_index=rec.req_index,
            epoch_full=rec.epoch_full,
            timestamp_s=self._last_ts,
            cwd_hash=self._cwd_hash,
            cwd_root_hash=self._cwd_root_hash,
            is_fresh_user_turn=self._pending_fresh_user,
            has_compact_after=False,
            has_clear_cmd=self._pending_clear_cmd,
            assistant_out_tokens=rec.output,
            searchable_text="\n".join(self._cur_turn_chunks),
            file_path_hashes=set(self._cur_turn_paths),
            topic_ident_hashes=set(self._cur_turn_idents),
            bash_commands=list(self._cur_turn_bash),
            expand_keys=set(self._cur_turn_expands),
            read_paths=set(self._cur_turn_reads),
        )
        self._pending_fresh_user = False
        self._pending_clear_cmd = False
        self._cur_turn_chunks.clear()
        self._cur_turn_paths.clear()
        self._cur_turn_idents.clear()
        self._cur_turn_bash.clear()
        self._cur_turn_expands.clear()
        self._cur_turn_reads.clear()

    def on_request_updated(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        snap = self.snapshots.get(rec.req_index)
        if snap is None:
            self.on_request_created(rec, row, pending)
            return
        snap.has_usage = rec.has_usage
        snap.full_input = rec.full_input
        snap.cache_read = rec.cache_read
        snap.cache_write_5m = rec.cache_write_5m
        snap.cache_write_1h = rec.cache_write_1h
        snap.fresh_input = rec.fresh_input
        snap.output = rec.output
        if self._last_ts is not None and snap.timestamp_s is None:
            snap.timestamp_s = self._last_ts
        tr = self.turn_traces.get(rec.req_index)
        if tr is not None:
            tr.assistant_out_tokens = rec.output
            if self._cur_turn_bash:
                tr.bash_commands.extend(self._cur_turn_bash)
                self._cur_turn_bash.clear()
            if self._cur_turn_expands:
                tr.expand_keys.update(self._cur_turn_expands)
                self._cur_turn_expands.clear()
            if self._cur_turn_reads:
                tr.read_paths.update(self._cur_turn_reads)
                self._cur_turn_reads.clear()


def pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def size_band_for_tokens(tokens: int) -> str:
    for name, lo, hi in LARGE_SIZE_BANDS:
        if tokens >= lo and (hi is None or tokens < hi):
            return name
    return LARGE_SIZE_BANDS[-1][0]


def carry_band_for_turns(turns: int) -> str:
    for name, lo, hi in CARRY_DURATION_BANDS:
        if turns >= lo and (hi is None or turns < hi):
            return name
    return CARRY_DURATION_BANDS[-1][0]
