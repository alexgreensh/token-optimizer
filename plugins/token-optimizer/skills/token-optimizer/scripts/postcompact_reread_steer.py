"""Opt-in steer text for the post-compact re-read guide (loaded only when steering is on)."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Mapping, Optional

from postcompact_reread import (
    MAX_LINE_COUNT_BYTES, MAX_OUTLINE_RATIO, MAX_RANGE_FRACTION, MIN_HOST_RESTORED_TOKENS,
    MIN_STEER_TOKENS, RANGE_PAD_LINES, _CODE_SUFFIXES, _MEDIA_OR_BINARY_SUFFIXES,
    _estimate_tokens, _merge_ranges, _ranges_line_count,
)

_FAST_DEF_RE = re.compile(
    r"^(?:[ \t]{0,4})(?:(?:async\s+)?(?:def|class)\s+[A-Za-z_]\w*|"
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|interface|type)\s+[A-Za-z_]\w*|"
    r"(?:pub\s+)?(?:fn|struct|enum|trait|impl|func)\s+(?:\([^)]*\)\s*)?[A-Za-z_]\w*)"
)


def _build_code_outline(file_path: str, max_chars: int) -> Optional[str]:
    """Zero-import <1ms outline of top-level/class definitions with line ranges."""
    try:
        st = os.stat(file_path)
        if st.st_size <= 0 or st.st_size > MAX_LINE_COUNT_BYTES:
            return None
        lines = Path(file_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    defs = [(i, (ln.strip()[:93].rstrip() + "..." if len(ln.strip()) > 96 else ln.strip()))
            for i, ln in enumerate(lines, start=1) if _FAST_DEF_RE.match(ln)]
    if not defs:
        return None
    total, out, used = len(lines), [], 0
    for i, (ln_no, sig) in enumerate(defs):
        end_ln = (defs[i + 1][0] - 1) if i + 1 < len(defs) else total
        row = f"L{ln_no}-{max(ln_no, end_ln)}  {sig}"
        if used + len(row) + 1 > max_chars:
            out.append(f"... (+{len(defs) - i} more definitions)")
            break
        out.append(row); used += len(row) + 1
    return "\n".join(out) if out else None


def _build_steer_payload(
    file_path: str,
    entry: Mapping[str, Any],
    *,
    max_context_chars: int,
) -> Optional[dict[str, Any]]:
    """Build zero-loss steering message for an eligible large unchanged post-compact re-read."""
    tok_est = int(entry.get("tokens_est") or 0)
    tlines = int(entry.get("total_lines") or 0)
    ext = str(entry.get("ext") or Path(file_path).suffix.lower())
    if ext in _MEDIA_OR_BINARY_SUFFIXES:
        return None
    name = str(entry.get("display_path") or Path(file_path).name)
    wr = entry.get("working_ranges") or []
    is_code = ext in _CODE_SUFFIXES

    # Strategy 1: exact unchanged file already restored by host compaction
    if entry.get("host_restored") and tok_est >= MIN_HOST_RESTORED_TOKENS:
        reason = (
            f"{name} (~{tok_est:,} tok) is unchanged and was already restored by compaction. "
            "Use Read(offset, limit) for specific lines, Edit directly, or re-issue Read for the full file."
        )
        ctx_lines = [
            f"[Token Optimizer] Post-compact re-read guide: {name} (~{tok_est:,} tok, {tlines} lines) "
            "is byte-identical to the copy restored by compaction in this epoch.",
        ]
        if wr and tlines > 0:
            padded = _merge_ranges(wr, pad=RANGE_PAD_LINES, max_line=tlines)
            if padded:
                a, b = padded[0]
                ctx_lines.append(f"Pre-compact working range: Read(offset={a}, limit={b - a + 1}).")
        ctx_lines.append("Re-issue Read with no offset/limit if you still need the full file.")
        context = "\n".join(ctx_lines)
        return {"strategy": "host_restored", "reason": reason, "context": context}

    # Strategy 2: pre-compact working ranges cover a focused slice (<= 60% of file)
    if wr and tok_est >= MIN_STEER_TOKENS and tlines > 0:
        padded = _merge_ranges(wr, pad=RANGE_PAD_LINES, max_line=tlines)
        if padded and (_ranges_line_count(padded) / float(tlines)) <= MAX_RANGE_FRACTION:
            a, b = padded[0]
            lim = b - a + 1
            suggestions = ", ".join(f"Read(offset={x}, limit={y - x + 1})" for x, y in padded[:3])
            reason = (
                f"{name} (~{tok_est:,} tok, {tlines} lines) is unchanged since before compaction. "
                f"Use {suggestions} for your working range, or re-issue Read for the full file."
            )
            ctx_lines = [
                f"[Token Optimizer] Post-compact re-read guide for {name} (~{tok_est:,} tok, {tlines} lines, unchanged):",
                f"Suggested ranged read: {suggestions}",
                "Re-issue Read with no offset/limit if you need the entire file.",
            ]
            if is_code:
                rem = max_context_chars - sum(len(x) + 1 for x in ctx_lines) - 40
                if rem >= 220:
                    outline = _build_code_outline(file_path, min(1100, rem))
                    if outline:
                        ctx_lines.append("")
                        ctx_lines.append("Outline (line ranges):")
                        ctx_lines.append(outline)
            context = "\n".join(ctx_lines)
            if len(context) <= max_context_chars:
                return {"strategy": "working_range", "reason": reason, "context": context}

    # Strategy 3: large unchanged code file -> outline with exact line numbers
    if is_code and tok_est >= MIN_STEER_TOKENS:
        header = (
            f"[Token Optimizer] Post-compact re-read guide for {name} (~{tok_est:,} tok, {tlines} lines, unchanged).\n"
            "Use Read(offset, limit) on the target symbol range below, or re-issue Read for the full file:"
        )
        rem = max_context_chars - len(header) - 20
        if rem >= 220:
            outline = _build_code_outline(file_path, rem)
            if outline:
                context = f"{header}\n{outline}"
                out_tok = _estimate_tokens(context)
                if out_tok <= int(tok_est * MAX_OUTLINE_RATIO) and len(context) <= max_context_chars:
                    reason = (
                        f"{name} (~{tok_est:,} tok) is unchanged since before compaction; "
                        "outline shown so you can Read(offset, limit). Re-issue Read for the full file."
                    )
                    return {"strategy": "code_outline", "reason": reason, "context": context}

    return None
