#!/usr/bin/env python3
"""Disjoint system_prompt decomposition, cross-layer duplication, and boilerplate meter.

Used by scripts/oracle_prefix_carry.py to decompose the `system_prompt` prefix class
into 10 strictly disjoint parts (summing identically to `system_prompt` tokens) and
quantify cross-layer exact-duplicate paragraphs and unchanged harness boilerplate.

Emits aggregates and closed-set part names ONLY (never file paths, directory names,
paragraph text, or user content). Compatible with Python 3.9 and `python3 -I -S -B`.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay

SYSTEM_PROMPT_PARTS: tuple[str, ...] = (
    "host_base_prompt",
    "output_style",
    "instruction_global",
    "instruction_project",
    "instruction_nested",
    "instruction_imported",
    "memory_blocks",
    "environment_context",
    "plugin_or_hook_blocks",
    "other",
)

# Parts eligible for cross-layer exact-duplicate paragraph detection.
_LAYERABLE_PARTS: frozenset[str] = frozenset({
    "instruction_global",
    "instruction_project",
    "instruction_nested",
    "instruction_imported",
    "memory_blocks",
    "output_style",
    "plugin_or_hook_blocks",
})

ALLOWED_SYSTEM_PROMPT_STRINGS: frozenset[str] = frozenset(
    {
        "system_prompt_decomposition",
        "by_part",
        "pct_of_system_prompt",
        "duplication_and_boilerplate",
        "duplicate_paragraphs_total",
        "duplicate_tokens_median",
        "duplicate_carried_tokens",
        "duplicate_carry_units",
        "duplicate_units_per_session",
        "duplicate_pct_of_system_prompt",
        "duplicate_pct_of_bill",
        "boilerplate_tokens_median",
        "boilerplate_carried_tokens",
        "boilerplate_carry_units",
        "boilerplate_units_per_session",
        "boilerplate_pct_of_system_prompt",
        "boilerplate_pct_of_bill",
        "combined_tokens_median",
        "combined_carried_tokens",
        "combined_carry_units",
        "combined_units_per_session",
        "combined_pct_of_system_prompt",
        "combined_pct_of_bill",
        "system_prompt_parts",
        "system_prompt_dup_tokens",
        "system_prompt_bp_tokens",
        "system_prompt_combined_tokens",
    }
    | set(SYSTEM_PROMPT_PARTS)
)

# Minimum size for a cross-layer duplicate paragraph (ignores tiny lines/dividers).
MIN_DUP_PARAGRAPH_CHARS = 60
MIN_DUP_PARAGRAPH_TOKENS = 15

# XML envelope tags that delimit disjoint blocks inside system_prompt strings.
_XML_ENVELOPE_RE = re.compile(
    r"(<(?P<tag>env|environment_context|workspace_context|system_info|"
    r"output-style|output_style|memory|auto-memory|"
    r"hook-context|hook_additional_context|plugin-instructions|mcp-instructions|"
    r"user_instructions|INSTRUCTIONS|claudeMd|imported-file|imported_file)"
    r"(?:\s[^>]*)?>[\s\S]*?</(?P=tag)>)",
    re.MULTILINE,
)

_CONTENTS_OF_RE = re.compile(
    r"^(?:---\s*)?Contents of\s+(?P<path>.+?)(?:\s*\((?P<hint>[^)]+)\))?\s*:\s*$"
)
_AGENTS_MD_HDR_RE = re.compile(
    r"^#{1,3}\s+AGENTS\.md\s+instructions(?:\s+for\s+(?P<path>.+?))?\s*:?\s*$",
    re.IGNORECASE,
)
_IMPORTED_HDR_RE = re.compile(
    r"^(?:#{1,3}\s+Imported(?:\s+from)?\s+(?P<path>.+?)\s*:?|"
    r"@(?P<atpath>\S+\.(?:md|txt|yaml|yml|json))\s*:?)\s*$",
    re.IGNORECASE,
)
_CLAUDE_MD_WRAPPER_RE = re.compile(r"^#{1,2}\s+claudeMd\b", re.IGNORECASE)
_MEMORY_HDR_RE = re.compile(
    r"^(?:#{1,2}\s+(?:auto\s+memory|MEMORY\.md|Memory)\b|"
    r"You have a persistent,\s*file-based memory system\b)",
    re.IGNORECASE,
)
_OUTPUT_STYLE_HDR_RE = re.compile(
    r"^(?:#{1,2}\s+Output\s+[Ss]tyle(?::|\b)|Output\s+[Ss]tyle:\s*|"
    r"You are using the\s+.+?\s+output style\b)",
    re.IGNORECASE,
)
_ENV_HDR_RE = re.compile(
    r"^(?:Here is useful information about the environment you are running in:|"
    r"gitStatus:|Current git status:|#{1,2}\s+Environment(?:\s+Context)?\b|"
    r"Primary working directory:)",
    re.IGNORECASE,
)
_HOOK_PLUGIN_HDR_RE = re.compile(
    r"^(?:SessionStart hook additional context:|Hook additional context:|"
    r"#{1,2}\s+(?:Plugin(?:\s+Instructions)?|MCP\s+[Ss]erver\s+[Ii]nstructions)\b)",
    re.IGNORECASE,
)
_HOST_BASE_HDR_RE = re.compile(
    r"^(?:x-anthropic-billing-header:|"
    r"You are Claude Code\b|You are Codex\b|You are an interactive CLI tool\b|"
    r"#{1,2}\s+(?:System|Doing tasks|Executing actions with care|Using your tools|"
    r"Tone and style|Tool usage policy|Following conventions|Task Management|"
    r"Actions|Git|Output efficiency)\b)",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

# Unchanged harness wrapper & starter template boilerplate patterns.
_BOILERPLATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*x-anthropic-billing-header:", re.IGNORECASE),
    re.compile(r"Codebase and user instructions are shown below\.?\s*Be sure to adhere", re.IGNORECASE),
    re.compile(r"IMPORTANT:\s*this context may or may not be relevant to your tasks", re.IGNORECASE),
    re.compile(r"As you answer the user'?s questions,\s*you can use the following context", re.IGNORECASE),
    re.compile(r"You have a persistent,\s*file-based memory system at\b", re.IGNORECASE),
    re.compile(r"^#{1,3}\s+(?:How to save memories|Types of memory|What NOT to save in memory|Accessing memories)\b", re.IGNORECASE | re.MULTILINE),
    re.compile(r"<!--\s*(?:Add|Insert|Put)\s+(?:your\s+)?(?:project\s+)?instructions\s+here\s*-->", re.IGNORECASE),
    re.compile(r"^\s*TODO:\s*(?:add|fill in)\s+(?:project\s+)?instructions\b", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^\s*#?\s*claudeMd\s*$", re.IGNORECASE),
    re.compile(r"^\s*</?INSTRUCTIONS>\s*$"),
    re.compile(r"A file called AGENTS\.md(?: exists| provides)", re.IGNORECASE),
)


@dataclass
class Segment:
    part: str
    text: str
    layer_id: str
    is_wrapper_boilerplate: bool = False


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _norm_path(raw: str) -> str:
    return raw.strip().strip("`'\"<>").replace("\\", "/").rstrip("/")


def _is_global_instruction_path(norm_path: str) -> bool:
    low = norm_path.lower()
    if low.startswith("~/") or low in ("~/.claude/claude.md", "~/claude.md", "~/.codex/agents.md"):
        return True
    # /Users/<user>/.claude/CLAUDE.md, /home/<user>/.claude/CLAUDE.md, /root/.claude/CLAUDE.md
    if re.search(r"/(?:users|home)/[^/]+/\.(?:claude|codex)/(?:claude|agents)\.md$", low):
        return True
    if re.search(r"/(?:users|home)/[^/]+/\.claude/rules/", low):
        return True
    if re.search(r"/(?:users|home)/[^/]+/(?:claude|agents)\.md$", low):
        return True
    if re.search(r"^/root/(?:\.(?:claude|codex)/)?(?:claude|agents)\.md$", low):
        return True
    return False


def _classify_contents_header(raw_path: str, raw_hint: Optional[str], session_cwd: str, seen_project_root: bool) -> tuple[str, str]:
    """Classify a `Contents of <path> (<hint>):` instruction block without ever retaining path text."""
    norm = _norm_path(raw_path)
    low = norm.lower()
    hint = (raw_hint or "").strip().lower()
    layer_id = "file:" + _sha16(low or hint or "unknown")

    if "/memory/" in low or low.endswith("/memory.md") or low == "memory.md":
        return "memory_blocks", layer_id
    if "import" in hint or "@import" in hint or "included" in hint:
        return "instruction_imported", layer_id
    if "global instructions" in hint or "user's private global" in hint:
        return "instruction_global", layer_id
    if _is_global_instruction_path(norm):
        return "instruction_global", layer_id

    base = low.rsplit("/", 1)[-1]
    is_std_instr = base in ("claude.md", "claude.local.md", "agents.md", "agents.override.md")
    if "/.claude/rules/" in low or low.startswith(".claude/rules/"):
        return "instruction_nested", layer_id
    if not is_std_instr:
        return "instruction_imported", layer_id

    cwd_norm = _norm_path(session_cwd).lower() if session_cwd else ""
    if cwd_norm:
        parent_dir = low.rsplit("/", 1)[0] if "/" in low else ""
        if parent_dir == cwd_norm or parent_dir == cwd_norm + "/.claude":
            return "instruction_project", layer_id
        # Either deeper subdirectory or parent ancestor in a monorepo -> nested/stacked project layer.
        return "instruction_nested", layer_id

    if "project instructions" in hint or "private project instructions" in hint:
        return ("instruction_nested" if seen_project_root else "instruction_project"), layer_id
    return ("instruction_nested" if seen_project_root else "instruction_project"), layer_id


def _classify_plain_block(text: str) -> str:
    """Fallback heuristic classification for a block without explicit section headers."""
    head = text.lstrip()[:600]
    if _HOST_BASE_HDR_RE.match(head):
        return "host_base_prompt"
    if _OUTPUT_STYLE_HDR_RE.match(head):
        return "output_style"
    if _MEMORY_HDR_RE.match(head):
        return "memory_blocks"
    if _ENV_HDR_RE.match(head):
        return "environment_context"
    if _HOOK_PLUGIN_HDR_RE.match(head):
        return "plugin_or_hook_blocks"
    low = head.lower()
    if any(sig in low for sig in (
        "you are claude code", "you are codex", "you are an interactive cli",
        "you are an expert", "anthropic's official cli", "x-anthropic-billing-header",
        "powered by the model", "tool usage policy", "doing tasks",
    )):
        return "host_base_prompt"
    if any(sig in low for sig in ("output style", "concise output style", "keep responses concise")):
        return "output_style"
    if any(sig in low for sig in ("working directory:", "platform:", "os version:", "today's date:", "gitstatus:")):
        return "environment_context"
    if any(sig in low for sig in ("auto memory", "memory.md", "file-based memory system")):
        return "memory_blocks"
    if any(sig in low for sig in ("sessionstart hook", "hook additional context", "mcp server instructions", "plugin instructions")):
        return "plugin_or_hook_blocks"
    return "other"


def _split_lines_with_headers(text: str, session_cwd: str, default_part: Optional[str] = None) -> list[Segment]:
    """Split a non-XML text block on recognized section headers while respecting code fences."""
    if not text or not text.strip():
        return []
    lines = text.splitlines(keepends=True)
    segments: list[Segment] = []
    cur_lines: list[str] = []
    cur_part: Optional[str] = default_part
    cur_layer: str = (default_part or "block") + ":0"
    cur_wrapper = False
    in_fence: Optional[str] = None
    seen_project_root = False
    seg_seq = 0

    def _flush() -> None:
        nonlocal seg_seq
        if not cur_lines:
            return
        chunk = "".join(cur_lines)
        if chunk.strip():
            part = cur_part if cur_part is not None else _classify_plain_block(chunk)
            lid = cur_layer if cur_part is not None else f"{part}:{seg_seq}"
            segments.append(Segment(part=part, text=chunk, layer_id=lid, is_wrapper_boilerplate=cur_wrapper))
            seg_seq += 1
        cur_lines.clear()

    for line in lines:
        stripped = line.strip()
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)[0]
            if in_fence is None:
                in_fence = marker
            elif in_fence == marker:
                in_fence = None
            cur_lines.append(line)
            continue
        if in_fence is not None:
            cur_lines.append(line)
            continue

        m_contents = _CONTENTS_OF_RE.match(stripped)
        if m_contents:
            _flush()
            part, lid = _classify_contents_header(
                m_contents.group("path"), m_contents.group("hint"), session_cwd, seen_project_root
            )
            if part == "instruction_project":
                seen_project_root = True
            cur_part, cur_layer, cur_wrapper = part, lid, False
            cur_lines.append(line)
            continue

        m_agents = _AGENTS_MD_HDR_RE.match(stripped)
        if m_agents:
            _flush()
            p = m_agents.group("path") or ""
            part, lid = _classify_contents_header(p + "/AGENTS.md" if p else "AGENTS.md", None, session_cwd, seen_project_root)
            if part == "instruction_project":
                seen_project_root = True
            cur_part, cur_layer, cur_wrapper = part, lid, False
            cur_lines.append(line)
            continue

        m_imp = _IMPORTED_HDR_RE.match(stripped)
        if m_imp:
            _flush()
            ip = m_imp.group("path") or m_imp.group("atpath") or "import"
            cur_part, cur_layer, cur_wrapper = "instruction_imported", "import:" + _sha16(_norm_path(ip).lower()), False
            cur_lines.append(line)
            continue

        if _CLAUDE_MD_WRAPPER_RE.match(stripped):
            _flush()
            cur_part, cur_layer, cur_wrapper = "host_base_prompt", f"host_wrapper:{seg_seq}", True
            cur_lines.append(line)
            continue

        if _OUTPUT_STYLE_HDR_RE.match(stripped):
            _flush()
            cur_part, cur_layer, cur_wrapper = "output_style", f"output_style:{seg_seq}", False
            cur_lines.append(line)
            continue

        if _MEMORY_HDR_RE.match(stripped):
            _flush()
            cur_part, cur_layer, cur_wrapper = "memory_blocks", f"memory:{seg_seq}", False
            cur_lines.append(line)
            continue

        if _ENV_HDR_RE.match(stripped):
            _flush()
            cur_part, cur_layer, cur_wrapper = "environment_context", f"env:{seg_seq}", False
            cur_lines.append(line)
            continue

        if _HOOK_PLUGIN_HDR_RE.match(stripped):
            _flush()
            cur_part, cur_layer, cur_wrapper = "plugin_or_hook_blocks", f"hook_plugin:{seg_seq}", False
            cur_lines.append(line)
            continue

        if _HOST_BASE_HDR_RE.match(stripped) and cur_part != "host_base_prompt":
            _flush()
            is_billing = stripped.lower().startswith("x-anthropic-billing-header:")
            cur_part, cur_layer, cur_wrapper = "host_base_prompt", f"host_base:{seg_seq}", is_billing
            cur_lines.append(line)
            continue

        cur_lines.append(line)

    _flush()
    return segments


def _split_block_into_segments(block_text: str, session_cwd: str) -> list[Segment]:
    """Split a block first by XML envelopes, then by markdown/section headers."""
    if not block_text or not block_text.strip():
        return []
    segments: list[Segment] = []
    pos = 0
    xml_seq = 0
    for m in _XML_ENVELOPE_RE.finditer(block_text):
        if m.start() > pos:
            segments.extend(_split_lines_with_headers(block_text[pos:m.start()], session_cwd))
        tag = m.group("tag")
        chunk = m.group(1)
        xml_seq += 1
        if tag in ("env", "environment_context", "workspace_context", "system_info"):
            segments.append(Segment("environment_context", chunk, f"xml_env:{xml_seq}"))
        elif tag in ("output-style", "output_style"):
            segments.append(Segment("output_style", chunk, f"xml_style:{xml_seq}"))
        elif tag in ("memory", "auto-memory"):
            segments.append(Segment("memory_blocks", chunk, f"xml_mem:{xml_seq}"))
        elif tag in ("hook-context", "hook_additional_context", "plugin-instructions", "mcp-instructions"):
            segments.append(Segment("plugin_or_hook_blocks", chunk, f"xml_hook:{xml_seq}"))
        elif tag == "user_instructions":
            inner = _split_lines_with_headers(chunk, session_cwd, default_part="instruction_global")
            segments.extend(inner or [Segment("instruction_global", chunk, f"xml_user_instr:{xml_seq}")])
        elif tag in ("imported-file", "imported_file"):
            segments.append(Segment("instruction_imported", chunk, f"xml_import:{xml_seq}"))
        elif tag in ("claudeMd", "INSTRUCTIONS"):
            inner = _split_lines_with_headers(chunk, session_cwd, default_part="instruction_project" if tag == "INSTRUCTIONS" else None)
            segments.extend(inner or [Segment("instruction_project", chunk, f"xml_{tag}:{xml_seq}")])
        pos = m.end()
    if pos < len(block_text):
        segments.extend(_split_lines_with_headers(block_text[pos:], session_cwd))
    return segments


def _extract_raw_blocks(raw_value: Any) -> list[str]:
    """Extract top-level text blocks from a raw system/system_prompt/base_instructions value."""
    if isinstance(raw_value, str):
        return [raw_value] if raw_value.strip() else []
    if isinstance(raw_value, list):
        out: list[str] = []
        for item in raw_value:
            txt = _replay.render(item)
            if txt.strip():
                out.append(txt)
        return out
    txt = _replay.render(raw_value)
    return [txt] if txt.strip() else []


_STANDALONE_TAG_RE = re.compile(
    r"^\s*</?(?:env|environment_context|workspace_context|system_info|"
    r"output-style|output_style|memory|auto-memory|"
    r"hook-context|hook_additional_context|plugin-instructions|mcp-instructions|"
    r"user_instructions|INSTRUCTIONS|claudeMd|imported-file|imported_file)(?:\s[^>]*)?>\s*$"
)


def _split_paragraphs(text: str) -> list[str]:
    """Split markdown text into blank-line-separated blocks, keeping code fences intact
    and separating leading layer/XML framing lines so body paragraph 1 matches cleanly."""
    blocks: list[str] = []
    cur: list[str] = []
    in_fence: Optional[str] = None
    for line in text.splitlines():
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)[0]
            if in_fence is None:
                in_fence = marker
            elif in_fence == marker:
                in_fence = None
            cur.append(line)
            continue
        if in_fence is None:
            stripped = line.strip()
            if not stripped:
                if cur:
                    blocks.append("\n".join(cur))
                    cur = []
                continue
            if (
                _CONTENTS_OF_RE.match(stripped)
                or _AGENTS_MD_HDR_RE.match(stripped)
                or _IMPORTED_HDR_RE.match(stripped)
                or _STANDALONE_TAG_RE.match(stripped)
            ):
                if cur:
                    blocks.append("\n".join(cur))
                    cur = []
                blocks.append(line)
                continue
        cur.append(line)
    if cur:
        blocks.append("\n".join(cur))
    return blocks


def _normalize_paragraph(block: str) -> str:
    return "\n".join(line.rstrip() for line in block.strip().splitlines())


def _is_heading_only(norm: str) -> bool:
    non_empty = [line.lstrip() for line in norm.splitlines() if line.strip()]
    return bool(non_empty) and all(line.startswith("#") for line in non_empty)


def _is_boilerplate_paragraph(norm: str, is_wrapper: bool) -> bool:
    if is_wrapper:
        return True
    return any(pat.search(norm) for pat in _BOILERPLATE_PATTERNS)


def _reconcile_part_tokens(raw_counts: dict[str, int], target_total: int) -> dict[str, int]:
    """Ensure sum(part_tokens) == target_total deterministically with zero drift."""
    out = {p: max(0, int(raw_counts.get(p, 0))) for p in SYSTEM_PROMPT_PARTS}
    if target_total <= 0:
        return {p: 0 for p in SYSTEM_PROMPT_PARTS}
    current = sum(out.values())
    if current == target_total:
        return out
    if current == 0:
        out["other"] = target_total
        return out
    # Proportional largest-remainder scaling preserves relative weights and exact sum.
    exact = {p: (out[p] * target_total) / current for p in SYSTEM_PROMPT_PARTS}
    floored = {p: int(exact[p]) for p in SYSTEM_PROMPT_PARTS}
    remainder = target_total - sum(floored.values())
    if remainder > 0:
        order = sorted(
            SYSTEM_PROMPT_PARTS,
            key=lambda p: (-(exact[p] - floored[p]), -out[p], p),
        )
        for p in order[:remainder]:
            floored[p] += 1
    return floored


class SystemPromptTracker:
    """Stateful per-session tracker decomposing system_prompt into disjoint parts + dedup/boilerplate."""

    def __init__(self) -> None:
        self.part_tokens: dict[str, int] = {p: 0 for p in SYSTEM_PROMPT_PARTS}
        self.seen_paragraphs: dict[str, str] = {}  # para_sha256 -> first layer_id
        self.duplicate_paragraphs_total: int = 0
        self.duplicate_tokens: int = 0
        self.boilerplate_tokens: int = 0
        self.combined_savable_tokens: int = 0

    def observe(self, raw_value: Any, total_tokens: int, session_cwd: str = "") -> None:
        """Decompose one unique system_prompt payload whose total tokens == total_tokens."""
        if total_tokens <= 0:
            return
        blocks = _extract_raw_blocks(raw_value)
        segments: list[Segment] = []
        for blk in blocks:
            segments.extend(_split_block_into_segments(blk, session_cwd))
        if not segments:
            self.part_tokens["other"] += total_tokens
            return

        raw_part_tok: dict[str, int] = {p: 0 for p in SYSTEM_PROMPT_PARTS}
        dup_tok_delta = 0
        bp_tok_delta = 0
        comb_tok_delta = 0

        for seg in segments:
            seg_tok = _replay.estimate_billed(seg.text)
            raw_part_tok[seg.part] += seg_tok
            seg_dup_tok = 0
            seg_bp_tok = 0
            seg_comb_tok = 0

            for para in _split_paragraphs(seg.text):
                norm = _normalize_paragraph(para)
                if not norm:
                    continue
                ptok = _replay.estimate_billed(norm)
                is_bp = _is_boilerplate_paragraph(norm, seg.is_wrapper_boilerplate)
                is_dup = False
                if (
                    seg.part in _LAYERABLE_PARTS
                    and len(norm) >= MIN_DUP_PARAGRAPH_CHARS
                    and ptok >= MIN_DUP_PARAGRAPH_TOKENS
                    and not _is_heading_only(norm)
                ):
                    ph = hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()
                    first_layer = self.seen_paragraphs.get(ph)
                    if first_layer is None:
                        self.seen_paragraphs[ph] = seg.layer_id
                    elif first_layer != seg.layer_id:
                        is_dup = True
                        self.duplicate_paragraphs_total += 1
                if is_dup:
                    seg_dup_tok += ptok
                if is_bp:
                    seg_bp_tok += ptok
                if is_dup or is_bp:
                    seg_comb_tok += ptok

            # Never exceed this segment's own token count.
            dup_tok_delta += min(seg_tok, seg_dup_tok)
            bp_tok_delta += min(seg_tok, seg_bp_tok)
            comb_tok_delta += min(seg_tok, seg_comb_tok)

        reconciled = _reconcile_part_tokens(raw_part_tok, total_tokens)
        for p in SYSTEM_PROMPT_PARTS:
            self.part_tokens[p] += reconciled[p]

        # Cap duplication/boilerplate deltas to total_tokens and preserve |A U B| <= |A| + |B|.
        raw_sum = max(1, sum(raw_part_tok.values()))
        scale = min(1.0, total_tokens / raw_sum)
        dup_scaled = min(total_tokens, int(round(dup_tok_delta * scale)))
        bp_scaled = min(total_tokens, int(round(bp_tok_delta * scale)))
        comb_scaled = min(
            total_tokens,
            dup_scaled + bp_scaled,
            max(dup_scaled, bp_scaled, int(round(comb_tok_delta * scale))),
        )
        self.duplicate_tokens += dup_scaled
        self.boilerplate_tokens += bp_scaled
        self.combined_savable_tokens += comb_scaled

    def snapshot(self) -> tuple[dict[str, int], int, int, int]:
        return (
            dict(self.part_tokens),
            self.duplicate_tokens,
            self.boilerplate_tokens,
            self.combined_savable_tokens,
        )


class DecompositionAccumulator:
    """Corpus-level accumulator for system_prompt parts, duplication, and boilerplate."""

    def __init__(self) -> None:
        self.part_carried_tokens: dict[str, int] = {p: 0 for p in SYSTEM_PROMPT_PARTS}
        self.part_carry_units: dict[str, float] = {p: 0.0 for p in SYSTEM_PROMPT_PARTS}
        self.part_sess_tok: dict[str, list[int]] = {p: [] for p in SYSTEM_PROMPT_PARTS}
        self.dup_paragraphs_total: int = 0
        self.dup_sess_tok: list[int] = []
        self.dup_carried_tokens: int = 0
        self.dup_carry_units: float = 0.0
        self.bp_sess_tok: list[int] = []
        self.bp_carried_tokens: int = 0
        self.bp_carry_units: float = 0.0
        self.comb_sess_tok: list[int] = []
        self.comb_carried_tokens: int = 0
        self.comb_carry_units: float = 0.0

    def add_request(self, st: Any, ref_mult: float) -> None:
        for p in SYSTEM_PROMPT_PARTS:
            ptok = st.sys_parts[p]
            if ptok > 0:
                self.part_carried_tokens[p] += ptok
                self.part_carry_units[p] += ptok * ref_mult
        if st.sys_dup > 0:
            self.dup_carried_tokens += st.sys_dup
            self.dup_carry_units += st.sys_dup * ref_mult
        if st.sys_bp > 0:
            self.bp_carried_tokens += st.sys_bp
            self.bp_carry_units += st.sys_bp * ref_mult
        if st.sys_comb > 0:
            self.comb_carried_tokens += st.sys_comb
            self.comb_carry_units += st.sys_comb * ref_mult

    def add_session(self, final_state: Any, duplicate_paragraphs: int) -> None:
        self.dup_paragraphs_total += int(duplicate_paragraphs)
        for p in SYSTEM_PROMPT_PARTS:
            self.part_sess_tok[p].append(final_state.sys_parts[p])
        self.dup_sess_tok.append(final_state.sys_dup)
        self.bp_sess_tok.append(final_state.sys_bp)
        self.comb_sess_tok.append(final_state.sys_comb)

    def build_report(self, *, sessions_count: int, sys_carry_units: float, ref_bill: float) -> dict[str, Any]:
        return build_decomposition_report(
            sessions_count=sessions_count,
            sys_carry_units=sys_carry_units,
            ref_bill=ref_bill,
            part_sess_tok=self.part_sess_tok,
            part_carried_tokens=self.part_carried_tokens,
            part_carry_units=self.part_carry_units,
            dup_paragraphs_total=self.dup_paragraphs_total,
            dup_sess_tok=self.dup_sess_tok,
            dup_carried_tokens=self.dup_carried_tokens,
            dup_carry_units=self.dup_carry_units,
            bp_sess_tok=self.bp_sess_tok,
            bp_carried_tokens=self.bp_carried_tokens,
            bp_carry_units=self.bp_carry_units,
            comb_sess_tok=self.comb_sess_tok,
            comb_carried_tokens=self.comb_carried_tokens,
            comb_carry_units=self.comb_carry_units,
        )


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def build_decomposition_report(
    *,
    sessions_count: int,
    sys_carry_units: float,
    ref_bill: float,
    part_sess_tok: dict[str, list[int]],
    part_carried_tokens: dict[str, int],
    part_carry_units: dict[str, float],
    dup_paragraphs_total: int,
    dup_sess_tok: list[int],
    dup_carried_tokens: int,
    dup_carry_units: float,
    bp_sess_tok: list[int],
    bp_carried_tokens: int,
    bp_carry_units: float,
    comb_sess_tok: list[int],
    comb_carried_tokens: int,
    comb_carry_units: float,
) -> dict[str, Any]:
    """Assemble the aggregates-only system_prompt_decomposition JSON section."""
    by_part = {
        p: {
            "tokens_median_per_session": int(round(statistics.median(part_sess_tok[p]))) if part_sess_tok[p] else 0,
            "tokens_max_per_session": max(part_sess_tok[p]) if part_sess_tok[p] else 0,
            "carried_tokens": int(part_carried_tokens[p]),
            "carry_units": round(part_carry_units[p], 2),
            "units_per_session": round(part_carry_units[p] / sessions_count, 2),
            "pct_of_system_prompt": _pct(part_carry_units[p], sys_carry_units),
            "pct_of_reference_bill": _pct(part_carry_units[p], ref_bill),
        }
        for p in SYSTEM_PROMPT_PARTS
    }
    return {
        "by_part": by_part,
        "duplication_and_boilerplate": {
            "duplicate_paragraphs_total": int(dup_paragraphs_total),
            "duplicate_tokens_median": int(round(statistics.median(dup_sess_tok))) if dup_sess_tok else 0,
            "duplicate_carried_tokens": int(dup_carried_tokens),
            "duplicate_carry_units": round(dup_carry_units, 2),
            "duplicate_units_per_session": round(dup_carry_units / sessions_count, 2),
            "duplicate_pct_of_system_prompt": _pct(dup_carry_units, sys_carry_units),
            "duplicate_pct_of_bill": _pct(dup_carry_units, ref_bill),
            "boilerplate_tokens_median": int(round(statistics.median(bp_sess_tok))) if bp_sess_tok else 0,
            "boilerplate_carried_tokens": int(bp_carried_tokens),
            "boilerplate_carry_units": round(bp_carry_units, 2),
            "boilerplate_units_per_session": round(bp_carry_units / sessions_count, 2),
            "boilerplate_pct_of_system_prompt": _pct(bp_carry_units, sys_carry_units),
            "boilerplate_pct_of_bill": _pct(bp_carry_units, ref_bill),
            "combined_tokens_median": int(round(statistics.median(comb_sess_tok))) if comb_sess_tok else 0,
            "combined_carried_tokens": int(comb_carried_tokens),
            "combined_carry_units": round(comb_carry_units, 2),
            "combined_units_per_session": round(comb_carry_units / sessions_count, 2),
            "combined_pct_of_system_prompt": _pct(comb_carry_units, sys_carry_units),
            "combined_pct_of_bill": _pct(comb_carry_units, ref_bill),
        },
    }


def format_decomposition_lines(decomp: dict[str, Any]) -> list[str]:
    """Render privacy-safe human-readable system_prompt decomposition lines (zero paths)."""
    by_part = decomp["by_part"]
    db = decomp["duplication_and_boilerplate"]
    lines = ["", "System Prompt Decomposition (disjoint parts):"]
    for p in SYSTEM_PROMPT_PARTS:
        r = by_part[p]
        lines.append(
            f"  {p:24} med_tok={r['tokens_median_per_session']:6} carry_u={r['carry_units']:11.2f} "
            f"({r['pct_of_system_prompt']:5.2f}% sys, {r['pct_of_reference_bill']:5.2f}% bill)"
        )
    lines.extend([
        "  Duplication & Boilerplate:",
        f"    cross_layer_duplicates  med_tok={db['duplicate_tokens_median']:6} "
        f"carry_u={db['duplicate_carry_units']:11.2f} ({db['duplicate_pct_of_bill']:5.2f}% bill, "
        f"paras={db['duplicate_paragraphs_total']})",
        f"    unchanged_boilerplate   med_tok={db['boilerplate_tokens_median']:6} "
        f"carry_u={db['boilerplate_carry_units']:11.2f} ({db['boilerplate_pct_of_bill']:5.2f}% bill)",
        f"    combined_disjoint       med_tok={db['combined_tokens_median']:6} "
        f"carry_u={db['combined_carry_units']:11.2f} ({db['combined_pct_of_bill']:5.2f}% bill)",
    ])
    return lines
