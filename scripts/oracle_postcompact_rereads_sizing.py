#!/usr/bin/env python3
"""Host-accurate sizing and closed-set classification for post-compact re-reads.

Sizes every Read (or Bash cat) tool result as the host actually bills it:
  - Image blocks (`image`, `image_url`, `input_image`, data URIs, raw base64
    images): billed via Anthropic's pixel formula `ceil((w * h) / 750)` (with
    1568px long-edge downscale, bounded `[85, 1600]`) using explicit dimensions
    or decoded PNG/GIF/JPEG/WebP headers, falling back to conservative 1,600
    tokens. NEVER billed as base64 text length.
  - PDF / document blocks (`document`, `application/pdf`): billed at 1,500
    tokens per page (using explicit page count, `pages` Read arg, or PDF
    `/Type /Page` markers, fallback 1 page). NEVER billed as base64 length.
  - Mixed list-of-block results (e.g. Jupyter `.ipynb` cells with text + PNG
    outputs), `tool_result` dict wrappers, and inline base64 media payloads
    inside JSON/notebook text: text blocks sized cleanly without JSON envelope
    overhead; media payloads stripped before regex/text sizing while hashing
    media bytes in-memory so byte-identity checks still work.

Pure Python 3.9 stdlib only; strictly in-memory and aggregates-only.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay

DEFAULT_IMAGE_TOKENS = int(_replay.DEFAULT_IMAGE_TOKENS)       # 1600
DEFAULT_DOCUMENT_TOKENS = int(_replay.DEFAULT_DOCUMENT_TOKENS)  # 1500

CODEMAP_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts",
})
CODE_SUFFIXES = CODEMAP_SUFFIXES | frozenset({
    ".go", ".rs", ".java", ".kt", ".kts", ".swift", ".c", ".cc", ".cpp", ".cxx",
    ".h", ".hh", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash", ".zsh", ".sql",
    ".html", ".css", ".scss", ".vue", ".svelte", ".scala", ".lua", ".zig",
})
MARKDOWN_SUFFIXES = frozenset({".md", ".mdx", ".markdown", ".rst"})
JSON_SUFFIXES = frozenset({".json", ".jsonl", ".ndjson", ".jsonc"})
IMAGE_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".ico", ".svg",
})
PDF_SUFFIXES = frozenset({".pdf"})
NOTEBOOK_SUFFIXES = frozenset({".ipynb"})
LOG_SUFFIXES = frozenset({".log", ".out", ".err"})

FILE_TYPE_CLASSES: tuple[str, ...] = (
    "code",
    "markdown",
    "json",
    "image",
    "pdf",
    "notebook",
    "log",
    "other",
)

RESULT_KINDS: tuple[str, ...] = (
    "text",
    "list_text_blocks",
    "image_block",
    "pdf_document_block",
    "mixed_text_and_media",
    "base64_in_text",
    "tool_result_wrapper",
    "bash_cat_read",
)

_READ_GUTTER_RE = re.compile(r"^\s*(\d+)(?:\u2192|\t)(.*)$")
_DEF_PATTERNS = (
    re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]{3,})"),
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|interface|type|const|let)\s+([A-Za-z_][A-Za-z0-9_]{3,})"),
    re.compile(r"^\s*(?:pub\s+)?(?:fn|struct|enum|trait|impl|func)\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]{3,})"),
)


@dataclass(frozen=True)
class SizedReadResult:
    clean_text: str
    text_tokens: int
    media_tokens: int
    total_tokens: int
    image_blocks: int
    pdf_blocks: int
    prevented_base64_tokens: int
    media_hash: str
    result_kind: str
    file_type: str


def _sha256_short(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8", errors="replace")).hexdigest()[:20]


def classify_file_type(ext: str, *, result_kind: str = "") -> str:
    e = str(ext or "").strip().lower()
    if e in CODE_SUFFIXES:
        return "code"
    if e in MARKDOWN_SUFFIXES:
        return "markdown"
    if e in JSON_SUFFIXES:
        return "json"
    if e in IMAGE_SUFFIXES:
        return "image"
    if e in PDF_SUFFIXES:
        return "pdf"
    if e in NOTEBOOK_SUFFIXES:
        return "notebook"
    if e in LOG_SUFFIXES:
        return "log"
    if result_kind == "image_block":
        return "image"
    if result_kind == "pdf_document_block":
        return "pdf"
    return "other"


_decode_image_dimensions = _replay.decode_image_dimensions
_estimate_pdf_pages = _replay.estimate_pdf_pages


def size_read_result(
    result: Any,
    *,
    ext: str = "",
    args: Optional[Mapping[str, Any]] = None,
    is_bash_cat: bool = False,
) -> SizedReadResult:
    """Size a Read or Bash-cat tool result via the ONE shared host-billed sizer."""
    sized = _replay.size_content(
        result,
        ext=ext,
        args=args,
        strip_system_reminder=True,
        compute_hashes=True,
    )
    has_media = (sized.image_blocks + sized.pdf_blocks) > 0
    has_meaningful_text = sized.text_tokens >= 10
    if is_bash_cat:
        result_kind = "bash_cat_read"
    elif sized.saw_base64_in_text:
        result_kind = "base64_in_text"
    elif has_media and has_meaningful_text:
        result_kind = "mixed_text_and_media"
    elif sized.pdf_blocks > 0:
        result_kind = "pdf_document_block"
    elif sized.image_blocks > 0:
        result_kind = "image_block"
    elif sized.saw_tool_result_wrapper:
        result_kind = "tool_result_wrapper"
    elif sized.saw_list_blocks:
        result_kind = "list_text_blocks"
    else:
        result_kind = "text"

    file_type = classify_file_type(ext, result_kind=result_kind)
    return SizedReadResult(
        clean_text=sized.clean_text,
        text_tokens=sized.text_tokens,
        media_tokens=sized.media_tokens,
        total_tokens=sized.total_tokens,
        image_blocks=sized.image_blocks,
        pdf_blocks=sized.pdf_blocks,
        prevented_base64_tokens=sized.prevented_base64_tokens,
        media_hash=sized.media_hash,
        result_kind=result_kind,
        file_type=file_type,
    )


def parse_read_lines(raw: str, offset: int = 0) -> list[tuple[int, str]]:
    """Strip Read line-number gutters (e.g. '   12->code') into [(line_no, text)]."""
    if not raw:
        return []
    raw_lines = raw.splitlines()
    parsed: list[tuple[int, str]] = []
    matched = 0
    for ln in raw_lines:
        m = _READ_GUTTER_RE.match(ln)
        if m:
            matched += 1
            parsed.append((int(m.group(1)), m.group(2)))
    if raw_lines and matched >= max(1, int(len(raw_lines) * 0.6)):
        return parsed
    start = offset if offset > 0 else 1
    return [(start + idx, ln) for idx, ln in enumerate(raw_lines)]


def normalized_body_hash(lines: Sequence[tuple[int, str]], media_hash: str = "") -> str:
    text_hash = _sha256_short("\n".join(text for _, text in lines)) if lines else ""
    if text_hash and media_hash:
        return _sha256_short(f"{text_hash}|{media_hash}")
    return text_hash or media_hash


def extract_defs(lines: Sequence[tuple[int, str]]) -> dict[str, tuple[int, int]]:
    """Map defined symbol names -> approximate (start_line, end_line) span."""
    defs: list[tuple[str, int]] = []
    for lno, text in lines:
        for pat in _DEF_PATTERNS:
            m = pat.match(text)
            if m:
                defs.append((m.group(1), lno))
                break
    out: dict[str, tuple[int, int]] = {}
    last_line = lines[-1][0] if lines else 1
    for idx, (sym, start_ln) in enumerate(defs):
        if sym in out:
            continue
        next_ln = defs[idx + 1][1] - 1 if idx + 1 < len(defs) else last_line
        end_ln = min(last_line, max(start_ln, min(next_ln, start_ln + 60)))
        out[sym] = (start_ln, end_ln)
    return out


def match_edit_lines(lines: Sequence[tuple[int, str]], old_string: str) -> list[tuple[int, int]]:
    """Locate exact line span(s) of Edit old_string inside parsed file lines."""
    if not lines or not old_string:
        return []
    needle = old_string.splitlines()
    if not needle:
        return []
    hay = [text for _, text in lines]
    n_len = len(needle)
    spans: list[tuple[int, int]] = []
    for i in range(0, len(hay) - n_len + 1):
        if hay[i] == needle[0] and hay[i:i + n_len] == needle:
            spans.append((lines[i][0], lines[i + n_len - 1][0]))
            if len(spans) >= 4:
                break
    if spans:
        return spans
    first_s = needle[0].strip()
    if len(first_s) >= 12:
        for i, h in enumerate(hay):
            if first_s in h:
                end_i = min(len(lines) - 1, i + n_len - 1)
                spans.append((lines[i][0], lines[end_i][0]))
                break
    return spans


def merge_spans(
    spans: Sequence[tuple[int, int]],
    *,
    pad: int = 0,
    min_ln: int = 1,
    max_ln: int = 10**7,
) -> list[tuple[int, int]]:
    if not spans:
        return []
    expanded = sorted(
        (max(min_ln, a - pad), min(max_ln, max(a, b) + pad))
        for a, b in spans
        if a > 0
    )
    if not expanded:
        return []
    merged: list[list[int]] = [[expanded[0][0], expanded[0][1]]]
    for a, b in expanded[1:]:
        if a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(x[0], x[1]) for x in merged]


def span_line_count(spans: Sequence[tuple[int, int]]) -> int:
    return sum(max(0, b - a + 1) for a, b in merge_spans(spans))


def spans_covered(needed: Sequence[tuple[int, int]], budget: Sequence[tuple[int, int]]) -> bool:
    """Return True iff every line in `needed` is contained in `budget`."""
    if not needed:
        return True
    if not budget:
        return False
    m_budget = merge_spans(budget)
    for na, nb in merge_spans(needed):
        if not any(ba <= na and nb <= bb for ba, bb in m_budget):
            return False
    return True


def percentiles(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"min": 0.0, "p25": 0.0, "p50": 0.0, "p75": 0.0, "p90": 0.0, "max": 0.0, "mean": 0.0}
    s = sorted(float(v) for v in values)
    n = len(s)

    def _q(p: float) -> float:
        idx = (n - 1) * p
        lo = int(math.floor(idx))
        hi = min(n - 1, lo + 1)
        frac = idx - lo
        return round(s[lo] * (1.0 - frac) + s[hi] * frac, 2)

    return {
        "min": round(s[0], 2), "p25": _q(0.25), "p50": _q(0.50),
        "p75": _q(0.75), "p90": _q(0.90), "max": round(s[-1], 2),
        "mean": round(sum(s) / float(n), 2),
    }


def format_skepticism_section(
    s4: Mapping[str, Any],
    *,
    identity_classes: Sequence[str],
    utilization_bands: Sequence[str],
    option_names: Sequence[str],
) -> list[str]:
    ov = s4["overview"]
    sd = s4["size_distribution_tokens"]
    td = s4["turns_carried_distribution"]
    co = s4["concentration"]
    ex = co["ex_top1_session"]
    pr = s4["precompact_recency"]
    us = s4["utilization_summary"]
    lines = [
        "",
        "4. Post-Compact File Re-Read Skepticism & Honest Option Pricing",
        f"  events={ov['total_reread_events']} (early={ov['early_epoch_events']}, late={ov['late_epoch_events']}, "
        f"whole={ov['whole_file_events']}, ranged={ov['ranged_events']}, code={ov['code_events']}, "
        f"noncode={ov['noncode_events']}, codemap={ov['codemap_supported_events']}, "
        f"media={ov['media_events']}, b64_prevented_tok={ov['base64_inflation_prevented_tokens']})",
        f"  cost: arr_tok={ov['total_arrival_tokens']} carry_tok={ov['total_carried_tokens']} "
        f"arr_u={ov['total_arrival_units']:.2f} carry_u={ov['total_carry_units']:.2f} "
        f"({ov['carry_share_pct']:.1f}% carry) total_u={ov['total_units']:.2f} ({ov['pct_of_bill']:.2f}% of bill; "
        f"code={ov['code_pct_of_bill']:.2f}%, noncode={ov['noncode_pct_of_bill']:.2f}%, codemap={ov['codemap_supported_pct_of_bill']:.2f}%)",
        f"  size_tok: min={sd['min']:.0f} p25={sd['p25']:.0f} p50={sd['p50']:.0f} p75={sd['p75']:.0f} "
        f"p90={sd['p90']:.0f} max={sd['max']:.0f} mean={sd['mean']:.0f}",
        f"  turns_carried: min={td['min']:.0f} p50={td['p50']:.0f} p90={td['p90']:.0f} max={td['max']:.0f} "
        f"mean={td['mean']:.1f} tok_weighted_mean={td['token_weighted_mean']:.1f}",
        f"  concentration: sessions={co['sessions_with_rereads']}, 80pct_sessions={co['sessions_for_80pct_units']} "
        f"({co['sessions_for_80pct_share_of_compacted']:.1f}% of compacted), 80pct_events={co['events_for_80pct_units']}, "
        f"top1_sess={co['top1_session_pct_of_reread_units']:.1f}%, top2_sess={co['top2_sessions_pct_of_reread_units']:.1f}%, "
        f"top1_ev={co['top1_event_pct_of_reread_units']:.1f}%",
        f"  ex_top1_session: rem_sessions={ex['remaining_sessions_with_rereads']} ev={ex['events']} "
        f"total_u={ex['total_units']:.2f} ({ex['pct_of_remaining_bill']:.2f}% of rem_bill, {ex['pct_of_full_bill']:.2f}% of full_bill), "
        f"combined_net={ex['combined_lever_net_units']:.2f} ({ex['combined_net_pct_of_remaining_bill']:.2f}% of rem_bill, "
        f"{ex['combined_net_pct_of_full_bill']:.2f}% of full_bill)",
        f"  precompact_recency (last N={pr['recent_turns_n']} turns): "
        f"full_read_recent={pr['recent_full_read_events']} of {ov['total_reread_events']} "
        f"({pr['recent_full_read_pct_of_events']:.1f}% of ev, "
        f"{pr['recent_full_read_pct_of_units']:.1f}% of units)",
        "  by_file_type:",
    ]
    for ft in FILE_TYPE_CLASSES:
        b = s4["by_file_type"][ft]
        if b["events"] > 0:
            lines.append(
                f"    {ft:16} ev={b['events']:4} arr_tok={b['arrival_tokens']:9} "
                f"units={b['total_units']:10.2f} reread_share={b['pct_of_reread_units']:5.1f}% bill={b['pct_of_bill']:5.2f}%"
            )
    lines.append("  by_result_kind:")
    for rk in RESULT_KINDS:
        b = s4["by_result_kind"][rk]
        if b["events"] > 0:
            lines.append(
                f"    {rk:22} ev={b['events']:4} arr_tok={b['arrival_tokens']:9} "
                f"units={b['total_units']:10.2f} reread_share={b['pct_of_reread_units']:5.1f}% bill={b['pct_of_bill']:5.2f}%"
            )
    lines.append("  content_identity:")
    for cid in identity_classes:
        b = s4["by_content_identity"][cid]
        if b["events"] > 0:
            lines.append(
                f"    {cid:32} ev={b['events']:4} arr_tok={b['arrival_tokens']:9} "
                f"units={b['total_units']:10.2f} reread_share={b['pct_of_reread_units']:5.1f}% bill={b['pct_of_bill']:5.2f}%"
            )
    lines.append(
        f"  utilization: edited={us['edited_events']} ref_only={us['referenced_only_events']} "
        f"unused={us['unused_events']} in_precompact_range={us['used_within_precompact_range_events']} "
        f"out_of_range={us['used_outside_precompact_range_events']} "
        f"mean_used_lines={us['mean_used_line_pct']:.1f}% tok_weighted={us['token_weighted_used_line_pct']:.1f}%"
    )
    for ub_name in utilization_bands:
        b = s4["by_utilization_band"][ub_name]
        if b["events"] > 0:
            lines.append(
                f"    {ub_name:26} ev={b['events']:4} arr_tok={b['arrival_tokens']:9} "
                f"units={b['total_units']:10.2f} reread_share={b['pct_of_reread_units']:5.1f}% bill={b['pct_of_bill']:5.2f}%"
            )
    lines.append("  honest_option_pricing (combined <= union of parts; unused_0pct prices widen-or-insist):")
    for opt_name in option_names:
        o = s4["option_pricing"][opt_name]
        lines.append(
            f"    {opt_name:28} elig={o['eligible_events']:3} hit={o['hit_events']:3} "
            f"miss={o['widen_or_miss_events']:3} gross={o['gross_saved_units']:10.2f} "
            f"ovh={o['overhead_units']:9.2f} pen={o['widen_penalty_units']:9.2f} "
            f"net={o['net_saved_units']:10.2f} ({o['net_pct_of_bill']:5.2f}% of bill)"
        )
    return lines
