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

import base64
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import sys
from typing import Any, Mapping, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_savings_hunt_parts as _hunt
    from scripts import oracle_workload_parse as _parse
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_savings_hunt_parts as _hunt
    import oracle_workload_parse as _parse

DEFAULT_IMAGE_TOKENS = int(_hunt.DEFAULT_IMAGE_TOKENS)       # 1600
DEFAULT_DOCUMENT_TOKENS = int(_hunt.DEFAULT_DOCUMENT_TOKENS)  # 1500
MAX_PDF_PAGES_ESTIMATE = 100
_IMAGE_LONG_EDGE_CAP = 1568
_BASE64_BLOB_MIN_CHARS = 1024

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

_DATA_URI_RE = re.compile(
    r"data:(image/[a-zA-Z0-9.+-]+|application/pdf);base64,([A-Za-z0-9+/=\r\n]{256,})"
)
_JSON_MEDIA_B64_RE = re.compile(
    r'"(image/(?:png|jpeg|jpg|webp|gif|bmp)|application/pdf)"\s*:\s*"([A-Za-z0-9+/=\r\n]{512,})"'
)
_RAW_B64_RE = re.compile(r"^[A-Za-z0-9+/=\r\n]+$")
_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z0-9_])")
_PAGES_ARG_RANGE_RE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$")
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


def _decode_b64_prefix(b64_str: str, max_b64_chars: int = 87380) -> bytes:
    """Decode up to ~64 KB from a base64 string without raising."""
    if not isinstance(b64_str, str) or not b64_str:
        return b""
    cleaned = "".join(b64_str[:max_b64_chars].split())
    pad_len = (len(cleaned) // 4) * 4
    if pad_len < 16:
        return b""
    try:
        return base64.b64decode(cleaned[:pad_len], validate=False)
    except Exception:
        return b""


def _decode_image_dimensions(raw: bytes) -> Optional[tuple[int, int]]:
    """Parse (width, height) from PNG, GIF, JPEG, or WebP header bytes."""
    n = len(raw)
    if n < 10:
        return None
    # PNG
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and n >= 24 and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        if 0 < w < 100_000 and 0 < h < 100_000:
            return int(w), int(h)
        return None
    # GIF
    if raw[:6] in (b"GIF87a", b"GIF89a") and n >= 10:
        w, h = struct.unpack("<HH", raw[6:10])
        if 0 < w < 100_000 and 0 < h < 100_000:
            return int(w), int(h)
        return None
    # WebP
    if raw[:4] == b"RIFF" and n >= 30 and raw[8:12] == b"WEBP":
        chunk = raw[12:16]
        if chunk == b"VP8X" and n >= 30:
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
            if 0 < w < 100_000 and 0 < h < 100_000:
                return w, h
        elif chunk == b"VP8 " and n >= 30 and raw[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", raw[26:30])
            w, h = w & 0x3FFF, h & 0x3FFF
            if 0 < w < 100_000 and 0 < h < 100_000:
                return int(w), int(h)
        elif chunk == b"VP8L" and n >= 25 and raw[20] == 0x2F:
            bits = int.from_bytes(raw[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            if 0 < w < 100_000 and 0 < h < 100_000:
                return int(w), int(h)
        return None
    # JPEG
    if raw[:2] == b"\xff\xd8":
        pos = 2
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        }
        while pos + 4 <= n:
            if raw[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and raw[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = raw[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[pos:pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in sof_markers and seg_len >= 7:
                h, w = struct.unpack(">HH", raw[pos + 3:pos + 7])
                if 0 < w < 100_000 and 0 < h < 100_000:
                    return int(w), int(h)
                return None
            pos += seg_len
    return None


def _image_tokens_from_dims(w: float, h: float) -> int:
    if w <= 0 or h <= 0:
        return DEFAULT_IMAGE_TOKENS
    long_edge = max(w, h)
    if long_edge > _IMAGE_LONG_EDGE_CAP:
        scale = float(_IMAGE_LONG_EDGE_CAP) / float(long_edge)
        w = w * scale
        h = h * scale
    return min(DEFAULT_IMAGE_TOKENS, max(85, int(math.ceil((w * h) / 750.0))))


def _price_image_block(blk: Mapping[str, Any], b64_data: str = "") -> int:
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    w = blk.get("width") if isinstance(blk.get("width"), (int, float)) else src.get("width")
    h = blk.get("height") if isinstance(blk.get("height"), (int, float)) else src.get("height")
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
        return _image_tokens_from_dims(float(w), float(h))
    if b64_data:
        dims = _decode_image_dimensions(_decode_b64_prefix(b64_data))
        if dims is not None:
            return _image_tokens_from_dims(float(dims[0]), float(dims[1]))
    return DEFAULT_IMAGE_TOKENS


def _estimate_pdf_pages(
    blk: Mapping[str, Any],
    b64_data: str = "",
    args: Optional[Mapping[str, Any]] = None,
) -> int:
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    for container in (blk, src):
        for k in ("page_count", "pages", "num_pages"):
            val = container.get(k)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return min(MAX_PDF_PAGES_ESTIMATE, val)
    if isinstance(args, Mapping):
        raw_pages = args.get("pages")
        if isinstance(raw_pages, str):
            m = _PAGES_ARG_RANGE_RE.match(raw_pages)
            if m:
                a = int(m.group(1))
                b = int(m.group(2)) if m.group(2) else a
                if b >= a > 0:
                    return min(MAX_PDF_PAGES_ESTIMATE, b - a + 1)
    if b64_data:
        raw = _decode_b64_prefix(b64_data, max_b64_chars=700_000)
        if raw.startswith(b"%PDF-"):
            found = len(_PDF_PAGE_RE.findall(raw))
            if found > 0:
                return min(MAX_PDF_PAGES_ESTIMATE, found)
    return 1


def _extract_b64_from_block(blk: Mapping[str, Any]) -> str:
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    for val in (src.get("data"), blk.get("data"), blk.get("base64")):
        if isinstance(val, str) and val:
            return val
    img_url = blk.get("image_url")
    url_s = img_url.get("url") if isinstance(img_url, Mapping) else (img_url if isinstance(img_url, str) else "")
    if isinstance(url_s, str) and ";base64," in url_s[:80]:
        return url_s.split(";base64,", 1)[1]
    return ""


def _is_image_block(blk: Mapping[str, Any]) -> bool:
    btype = str(blk.get("type") or "").strip().lower()
    if btype in ("image", "image_url", "input_image"):
        return True
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    mt = str(src.get("media_type") or blk.get("media_type") or "").strip().lower()
    return mt.startswith("image/") and bool(_extract_b64_from_block(blk))


def _is_pdf_document_block(blk: Mapping[str, Any]) -> bool:
    btype = str(blk.get("type") or "").strip().lower()
    if btype == "document":
        return True
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    mt = str(src.get("media_type") or blk.get("media_type") or "").strip().lower()
    return mt == "application/pdf" and bool(_extract_b64_from_block(blk))


def _looks_like_standalone_base64(text: str) -> bool:
    if len(text) < _BASE64_BLOB_MIN_CHARS:
        return False
    sample = text[:2048].strip()
    return bool(sample) and " " not in sample and bool(_RAW_B64_RE.fullmatch(sample))


def size_read_result(
    result: Any,
    *,
    ext: str = "",
    args: Optional[Mapping[str, Any]] = None,
    is_bash_cat: bool = False,
) -> SizedReadResult:
    """Size a Read or Bash-cat tool result as the host bills it (never base64 text length)."""
    text_parts: list[str] = []
    media_hashes: list[str] = []
    media_tokens = 0
    image_blocks = 0
    pdf_blocks = 0
    prevented_b64 = 0
    saw_list_blocks = False
    saw_tool_result_wrapper = False
    saw_base64_in_text = False

    def _record_media_b64(mime: str, payload: str, blk: Mapping[str, Any]) -> None:
        nonlocal media_tokens, image_blocks, pdf_blocks, prevented_b64
        if payload and len(payload) >= 256:
            prevented_b64 += _replay.estimate(payload)
            media_hashes.append(_sha256_short(f"{mime}:{payload}"))
        else:
            media_hashes.append(_sha256_short(f"{mime}:{json.dumps(blk, sort_keys=True, default=str)[:256]}"))
        if mime == "application/pdf":
            pages = _estimate_pdf_pages(blk, payload, args)
            media_tokens += pages * DEFAULT_DOCUMENT_TOKENS
            pdf_blocks += 1
        else:
            media_tokens += _price_image_block(blk, payload)
            image_blocks += 1

    def _process_string(raw_s: str) -> None:
        nonlocal saw_base64_in_text
        if not raw_s:
            return
        clean_s, _ = _parse.strip_system_reminder(raw_s)
        if not clean_s:
            return
        stripped = clean_s.strip()

        # Case 1: standalone raw base64 payload (never price as text chars)
        if _looks_like_standalone_base64(stripped):
            saw_base64_in_text = True
            head = _decode_b64_prefix(stripped, max_b64_chars=4096)
            mime = "application/pdf" if (head.startswith(b"%PDF-") or ext.lower() == ".pdf") else "image/unknown"
            _record_media_b64(mime, stripped, {})
            return

        # Case 2: embedded data:image/...;base64,... or data:application/pdf;base64,...
        def _repl_data_uri(m: re.Match) -> str:
            nonlocal saw_base64_in_text
            saw_base64_in_text = True
            _record_media_b64(m.group(1).lower(), m.group(2), {})
            return "[media]"

        work = _DATA_URI_RE.sub(_repl_data_uri, clean_s)

        # Case 3: JSON/notebook embedded media base64 strings ("image/png": "iVBOR...")
        def _repl_json_media(m: re.Match) -> str:
            nonlocal saw_base64_in_text
            saw_base64_in_text = True
            _record_media_b64(m.group(1).lower(), m.group(2), {})
            return f'"{m.group(1)}":"[media]"'

        work = _JSON_MEDIA_B64_RE.sub(_repl_json_media, work)
        if work.strip():
            text_parts.append(work)

    def _walk(val: Any) -> None:
        nonlocal saw_list_blocks, saw_tool_result_wrapper
        if val is None or isinstance(val, bool):
            return
        if isinstance(val, str):
            _process_string(val)
            return
        if isinstance(val, list):
            if any(isinstance(x, dict) for x in val):
                saw_list_blocks = True
            for item in val:
                _walk(item)
            return
        if isinstance(val, dict):
            btype = str(val.get("type") or "").strip().lower()
            if btype == "tool_result" and "content" in val:
                saw_tool_result_wrapper = True
                _walk(val.get("content"))
                return
            if _is_pdf_document_block(val):
                _record_media_b64("application/pdf", _extract_b64_from_block(val), val)
                return
            if _is_image_block(val):
                src = val.get("source") if isinstance(val.get("source"), Mapping) else {}
                mt = str(src.get("media_type") or val.get("media_type") or "image/unknown").lower()
                _record_media_b64(mt, _extract_b64_from_block(val), val)
                return
            if btype == "text" and isinstance(val.get("text"), str):
                _process_string(val["text"])
                return
            if isinstance(val.get("file"), Mapping) and isinstance(val["file"].get("content"), str):
                saw_tool_result_wrapper = True
                _process_string(val["file"]["content"])
                return
            if "stdout" in val or "stderr" in val:
                for k in ("stdout", "stderr"):
                    if isinstance(val.get(k), str) and val[k]:
                        _process_string(val[k])
                return
            for key in ("text", "content", "output", "result"):
                if key in val:
                    _walk(val[key])
                    return
            # Structured non-media JSON dict fallback
            _process_string(json.dumps(val, ensure_ascii=False, sort_keys=True))
            return
        _process_string(str(val))

    _walk(result)

    clean_text = "\n".join(text_parts)
    text_tokens = _replay.estimate(clean_text) if clean_text.strip() else 0
    total_tokens = text_tokens + media_tokens
    media_hash = _sha256_short("|".join(media_hashes)) if media_hashes else ""

    # Determine closed-set result_kind
    has_media = (image_blocks + pdf_blocks) > 0
    has_meaningful_text = text_tokens >= 10
    if is_bash_cat:
        result_kind = "bash_cat_read"
    elif saw_base64_in_text:
        result_kind = "base64_in_text"
    elif has_media and has_meaningful_text:
        result_kind = "mixed_text_and_media"
    elif pdf_blocks > 0:
        result_kind = "pdf_document_block"
    elif image_blocks > 0:
        result_kind = "image_block"
    elif saw_tool_result_wrapper:
        result_kind = "tool_result_wrapper"
    elif saw_list_blocks:
        result_kind = "list_text_blocks"
    else:
        result_kind = "text"

    file_type = classify_file_type(ext, result_kind=result_kind)
    return SizedReadResult(
        clean_text=clean_text,
        text_tokens=text_tokens,
        media_tokens=media_tokens,
        total_tokens=total_tokens,
        image_blocks=image_blocks,
        pdf_blocks=pdf_blocks,
        prevented_base64_tokens=prevented_b64,
        media_hash=media_hash,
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
