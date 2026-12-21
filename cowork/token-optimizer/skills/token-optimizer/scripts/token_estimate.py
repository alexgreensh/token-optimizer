"""Shared, calibrated token estimator and host-billed content sizer (U-F).

One estimator consumed everywhere a token count is derived from text, bytes,
tool results, attachments, or messages:
  * Plain text: calibrated heuristic (3.3 chars/token for Latin/code, ~1.0
    token/char for CJK) via ``estimate_tokens`` / ``estimate_tokens_from_bytes``.
  * Host-billed media & structured content (``size_content``,
    ``estimate_host_billed_tokens``, ``estimate_file_tokens``):
      - Image blocks (``image``, ``image_url``, ``input_image``, MCP image
        resources, data URIs, raw base64 images): billed via Anthropic's pixel
        formula ``ceil((w * h) / 750)`` after 1568px long-edge downscale,
        bounded ``[85, 1600]``, using explicit dimensions or decoded
        PNG/GIF/JPEG/WebP headers, falling back to conservative 1,600 tokens.
        NEVER billed as base64 string length.
      - PDF / document blocks (``document``, ``application/pdf``): billed at
        1,500 tokens per page (explicit page count, ``pages`` Read arg, or PDF
        ``/Type /Page`` markers, fallback 1 page). NEVER billed as base64 length.
      - Base64-in-text (data URIs, JSON/notebook embedded media, standalone raw
        base64, or raw PNG/JPEG/GIF/WebP/PDF base64 payloads inside text):
        stripped before text sizing and priced as host-billed media.
      - List-of-block content walked recursively; wrappers (``tool_result``,
        ``file.content``, ``stdout``/``stderr``, text blocks, attachment dicts)
        unwrapped cleanly.

Pure Python 3.9 stdlib only; heavy helpers import lazily so ``import token_estimate``
stays sub-millisecond on hook hot paths.
"""
from __future__ import annotations

from math import ceil
from typing import Any, Mapping, Optional

# Characters per token for non-CJK (Latin / code / punctuation) text.
CODE_CHARS_PER_TOKEN = 3.3

# CJK and other ideographic scripts tokenize at roughly one token per character.
_CJK_TOKENS_PER_CHAR = 1.0

# Host-billed media sizing constants (single source of truth).
DEFAULT_IMAGE_TOKENS = 1600
DEFAULT_DOCUMENT_TOKENS = 1500
DEFAULT_BINARY_MEDIA_TOKENS = 1600
MAX_PDF_PAGES_ESTIMATE = 100
_IMAGE_LONG_EDGE_CAP = 1568
_BASE64_BLOB_MIN_CHARS = 1024
_MEDIA_MAGIC_B64_MIN_CHARS = 256

_IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".ico",
})
_PDF_EXTS = frozenset({".pdf"})
_ATT_SKIP_KEYS = frozenset({
    "type", "isInitial", "hookEvent", "hookName", "command", "toolUseID",
})

# Fast C-level substring triggers for base64-in-text detection.
_B64_FAST_MARKERS = (
    ";base64,",
    '"image/',
    "'image/",
    '"application/pdf"',
    "'application/pdf'",
    "iVBORw0KGgo",
    "/9j/",
    "R0lGOD",
    "UklGR",
    "JVBERi0",
    '"base64"',
    '"blob"',
    '"image_data"',
    '"pdf_data"',
)

_REGEX_CACHE: Optional[dict[str, Any]] = None


def _is_cjk(ch: str) -> bool:
    """True for CJK ideographs, kana, Hangul, and full-width forms."""
    o = ord(ch)
    return (
        0x3040 <= o <= 0x30FF      # Hiragana + Katakana
        or 0x3400 <= o <= 0x4DBF   # CJK Ext A
        or 0x4E00 <= o <= 0x9FFF   # CJK Unified
        or 0xAC00 <= o <= 0xD7A3   # Hangul syllables
        or 0xF900 <= o <= 0xFAFF   # CJK compatibility ideographs
        or 0xFF00 <= o <= 0xFFEF   # Half/full-width forms
        or 0x20000 <= o <= 0x2FA1F  # CJK Ext B-F + supplement
    )


def estimate_tokens(text: str) -> int:
    """Estimate token count for a plain text string.

    CJK characters are counted ~1 token each; the remainder at
    ``CODE_CHARS_PER_TOKEN``. Returns 0 for empty input, else at least 1.
    """
    if not text:
        return 0
    if text.isascii():
        return max(1, ceil(len(text) / CODE_CHARS_PER_TOKEN))
    cjk = sum(1 for ch in text if _is_cjk(ch))
    other = len(text) - cjk
    est = ceil(other / CODE_CHARS_PER_TOKEN) + ceil(cjk * _CJK_TOKENS_PER_CHAR)
    return max(1, est)


def estimate_tokens_from_bytes(n_bytes: int) -> int:
    """Estimate tokens from a byte count for plain text when content is not in hand."""
    if not n_bytes or n_bytes <= 0:
        return 0
    return max(1, ceil(n_bytes / CODE_CHARS_PER_TOKEN))


def _regexes() -> dict[str, Any]:
    global _REGEX_CACHE
    if _REGEX_CACHE is None:
        import re  # noqa: PLC0415
        _REGEX_CACHE = {
            "data_uri": re.compile(
                r"data:(image/[a-zA-Z0-9.+-]+|application/pdf);base64,([A-Za-z0-9+/=\r\n]{64,})"
            ),
            "json_media": re.compile(
                r'"(image/(?:png|jpeg|jpg|webp|gif|bmp)|application/pdf)"\s*:\s*"([A-Za-z0-9+/=\r\n]{256,})"'
            ),
            "json_b64_key": re.compile(
                r'"(base64|blob|image_data|pdf_data)"\s*:\s*"([A-Za-z0-9+/=\r\n]{512,})"'
            ),
            "magic_b64": re.compile(
                r"(?:iVBORw0KGgo|/9j/[A-Za-z0-9+/]|R0lGOD[ld]h|UklGR|JVBERi0)[A-Za-z0-9+/=\r\n]{250,}"
            ),
            "raw_b64": re.compile(r"^[A-Za-z0-9+/=\r\n]+$"),
            "pdf_page": re.compile(rb"/Type\s*/Page(?![A-Za-z0-9_])"),
            "pages_arg": re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$"),
            "sys_rem": re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.IGNORECASE),
        }
    return _REGEX_CACHE


class SizedContent:
    """Host-billed sizing breakdown for a tool result, attachment, or message."""

    __slots__ = (
        "clean_text",
        "text_tokens",
        "media_tokens",
        "total_tokens",
        "image_blocks",
        "pdf_blocks",
        "media_blocks",
        "prevented_base64_tokens",
        "media_hash",
        "saw_list_blocks",
        "saw_tool_result_wrapper",
        "saw_base64_in_text",
    )

    def __init__(
        self,
        *,
        clean_text: str,
        text_tokens: int,
        media_tokens: int,
        total_tokens: int,
        image_blocks: int,
        pdf_blocks: int,
        media_blocks: int,
        prevented_base64_tokens: int,
        media_hash: str = "",
        saw_list_blocks: bool = False,
        saw_tool_result_wrapper: bool = False,
        saw_base64_in_text: bool = False,
    ) -> None:
        self.clean_text = clean_text
        self.text_tokens = text_tokens
        self.media_tokens = media_tokens
        self.total_tokens = total_tokens
        self.image_blocks = image_blocks
        self.pdf_blocks = pdf_blocks
        self.media_blocks = media_blocks
        self.prevented_base64_tokens = prevented_base64_tokens
        self.media_hash = media_hash
        self.saw_list_blocks = saw_list_blocks
        self.saw_tool_result_wrapper = saw_tool_result_wrapper
        self.saw_base64_in_text = saw_base64_in_text


def _sha256_short(data: str) -> str:
    import hashlib  # noqa: PLC0415
    return hashlib.sha256(data.encode("utf-8", errors="replace")).hexdigest()[:20]


def _decode_b64_prefix(b64_str: str, max_b64_chars: int = 87380) -> bytes:
    """Decode up to ~64 KB from a base64 string without raising."""
    if not isinstance(b64_str, str) or not b64_str:
        return b""
    cleaned = "".join(b64_str[:max_b64_chars].split())
    pad_len = (len(cleaned) // 4) * 4
    if pad_len < 16:
        return b""
    import base64  # noqa: PLC0415
    try:
        return base64.b64decode(cleaned[:pad_len], validate=False)
    except Exception:
        return b""


def decode_image_dimensions(raw: bytes) -> Optional[tuple[int, int]]:
    """Parse (width, height) from PNG, GIF, JPEG, or WebP header bytes."""
    n = len(raw)
    if n < 10:
        return None
    import struct  # noqa: PLC0415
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


def image_tokens_from_dims(w: float, h: float) -> int:
    if w <= 0 or h <= 0:
        return DEFAULT_IMAGE_TOKENS
    long_edge = max(w, h)
    if long_edge > _IMAGE_LONG_EDGE_CAP:
        scale = float(_IMAGE_LONG_EDGE_CAP) / float(long_edge)
        w = w * scale
        h = h * scale
    return min(DEFAULT_IMAGE_TOKENS, max(85, int(ceil((w * h) / 750.0))))


def _extract_b64_from_block(blk: Mapping[str, Any]) -> str:
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    fobj = blk.get("file") if isinstance(blk.get("file"), Mapping) else {}
    robj = blk.get("resource") if isinstance(blk.get("resource"), Mapping) else {}
    for val in (
        src.get("data"), blk.get("data"), blk.get("base64"),
        fobj.get("base64"), fobj.get("data"), robj.get("blob"),
    ):
        if isinstance(val, str) and val:
            return val
    img_url = blk.get("image_url")
    url_s = img_url.get("url") if isinstance(img_url, Mapping) else (img_url if isinstance(img_url, str) else "")
    if isinstance(url_s, str) and ";base64," in url_s[:80]:
        return url_s.split(";base64,", 1)[1]
    return ""


def estimate_image_block_tokens(blk: Mapping[str, Any], b64_data: str = "") -> int:
    """Host-billed vision tokens for an image block (never base64 text length)."""
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    fobj = blk.get("file") if isinstance(blk.get("file"), Mapping) else {}
    for container in (blk, src, fobj):
        w = container.get("width")
        h = container.get("height")
        if (
            isinstance(w, (int, float)) and not isinstance(w, bool)
            and isinstance(h, (int, float)) and not isinstance(h, bool)
            and w > 0 and h > 0
        ):
            return image_tokens_from_dims(float(w), float(h))
    payload = b64_data or _extract_b64_from_block(blk)
    if payload:
        dims = decode_image_dimensions(_decode_b64_prefix(payload))
        if dims is not None:
            return image_tokens_from_dims(float(dims[0]), float(dims[1]))
    return DEFAULT_IMAGE_TOKENS


def estimate_pdf_pages(
    blk: Mapping[str, Any],
    b64_data: str = "",
    args: Optional[Mapping[str, Any]] = None,
) -> int:
    """Conservative PDF page count from explicit metadata, Read args, or PDF header."""
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    fobj = blk.get("file") if isinstance(blk.get("file"), Mapping) else {}
    for container in (blk, src, fobj):
        for k in ("page_count", "pages", "num_pages"):
            val = container.get(k)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return min(MAX_PDF_PAGES_ESTIMATE, val)
    if isinstance(args, Mapping):
        raw_pages = args.get("pages")
        if isinstance(raw_pages, str):
            m = _regexes()["pages_arg"].match(raw_pages)
            if m:
                a = int(m.group(1))
                b = int(m.group(2)) if m.group(2) else a
                if b >= a > 0:
                    return min(MAX_PDF_PAGES_ESTIMATE, b - a + 1)
    payload = b64_data or _extract_b64_from_block(blk)
    if payload:
        raw = _decode_b64_prefix(payload, max_b64_chars=700_000)
        if raw.startswith(b"%PDF-"):
            found = len(_regexes()["pdf_page"].findall(raw))
            if found > 0:
                return min(MAX_PDF_PAGES_ESTIMATE, found)
    return 1


def is_image_block(blk: Any) -> bool:
    if not isinstance(blk, Mapping):
        return False
    btype = str(blk.get("type") or "").strip().lower()
    if btype in ("image", "image_url", "input_image"):
        return True
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    robj = blk.get("resource") if isinstance(blk.get("resource"), Mapping) else {}
    mt = str(src.get("media_type") or blk.get("media_type") or robj.get("mimeType") or "").strip().lower()
    return mt.startswith("image/") and bool(_extract_b64_from_block(blk))


def is_pdf_document_block(blk: Any) -> bool:
    if not isinstance(blk, Mapping):
        return False
    btype = str(blk.get("type") or "").strip().lower()
    if btype == "document":
        return True
    src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
    robj = blk.get("resource") if isinstance(blk.get("resource"), Mapping) else {}
    mt = str(src.get("media_type") or blk.get("media_type") or robj.get("mimeType") or "").strip().lower()
    return mt == "application/pdf" and bool(_extract_b64_from_block(blk))


def is_other_binary_media_block(blk: Any) -> bool:
    if not isinstance(blk, Mapping):
        return False
    btype = str(blk.get("type") or "").strip().lower()
    if btype in ("audio", "video"):
        return True
    robj = blk.get("resource") if isinstance(blk.get("resource"), Mapping) else {}
    return isinstance(robj.get("blob"), str) and bool(robj.get("blob"))


def is_media_block(blk: Any) -> bool:
    return is_image_block(blk) or is_pdf_document_block(blk) or is_other_binary_media_block(blk)


def _might_contain_base64(text: str) -> bool:
    n = len(text)
    if n < 64:
        return False
    for marker in _B64_FAST_MARKERS:
        if marker in text:
            return True
    if n >= _BASE64_BLOB_MIN_CHARS:
        sample = text[:256].lstrip()
        if sample and " " not in sample and "\t" not in sample:
            return True
    return False


def _looks_like_standalone_base64(text: str) -> bool:
    n = len(text)
    if n < _MEDIA_MAGIC_B64_MIN_CHARS:
        return False
    sample = text[:2048].strip()
    if not sample or " " in sample or "\t" in sample:
        return False
    if not _regexes()["raw_b64"].fullmatch(sample):
        return False
    compact = "".join(sample.split())
    if compact.startswith(("iVBORw0KGgo", "/9j/", "R0lGOD", "UklGR", "JVBERi0")):
        head = _decode_b64_prefix(compact, max_b64_chars=512)
        if (
            head.startswith(b"\x89PNG\r\n\x1a\n")
            or head.startswith(b"\xff\xd8\xff")
            or head[:6] in (b"GIF87a", b"GIF89a")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
            or head.startswith(b"%PDF-")
        ):
            return True
    if n < _BASE64_BLOB_MIN_CHARS:
        return False
    # Reject degenerate single-char runs ("aaaa...") and hex strings (<=16 unique chars).
    if len(set(compact)) < 20:
        return False
    has_upper = any("A" <= ch <= "Z" for ch in compact)
    has_lower = any("a" <= ch <= "z" for ch in compact)
    has_digit = any("0" <= ch <= "9" for ch in compact)
    return has_upper and has_lower and has_digit


def _mime_from_b64_bytes(payload: str, ext: str = "") -> str:
    head = _decode_b64_prefix(payload, max_b64_chars=4096)
    if head.startswith(b"%PDF-") or ext.lower() == ".pdf":
        return "application/pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "image/unknown"


def size_content(
    value: Any,
    *,
    ext: str = "",
    args: Optional[Mapping[str, Any]] = None,
    strip_system_reminder: bool = False,
    walk_attachment: bool = False,
    compute_hashes: bool = False,
) -> SizedContent:
    """Size any tool result, attachment, or message as the host bills it.

    Guarantees:
      - Images billed by pixel formula (or 1,600 fallback), never base64 length.
      - PDFs billed by page count * 1,500, never base64 length.
      - Base64-in-text (data URIs, JSON media, magic-header payloads, standalone
        base64) stripped before text sizing.
      - Lists of content blocks walked recursively; wrappers unwrapped.
    """
    # Ultra-fast path for ordinary plain strings (99.9%+ of runtime hook calls).
    if isinstance(value, str) and not strip_system_reminder and not _might_contain_base64(value):
        tok = estimate_tokens(value) if value.strip() else 0
        return SizedContent(
            clean_text=value,
            text_tokens=tok,
            media_tokens=0,
            total_tokens=tok,
            image_blocks=0,
            pdf_blocks=0,
            media_blocks=0,
            prevented_base64_tokens=0,
        )

    text_parts: list[str] = []
    media_hashes: list[str] = []
    media_tokens = 0
    image_blocks = 0
    pdf_blocks = 0
    other_media_blocks = 0
    prevented_b64 = 0
    saw_list_blocks = False
    saw_tool_result_wrapper = False
    saw_base64_in_text = False

    def _record_media(mime: str, payload: str, blk: Mapping[str, Any]) -> None:
        nonlocal media_tokens, image_blocks, pdf_blocks, other_media_blocks, prevented_b64
        if payload and len(payload) >= 128:
            prevented_b64 += estimate_tokens(payload)
            if compute_hashes:
                media_hashes.append(_sha256_short(f"{mime}:{payload}"))
        elif compute_hashes:
            import json  # noqa: PLC0415
            media_hashes.append(_sha256_short(f"{mime}:{json.dumps(blk, sort_keys=True, default=str)[:256]}"))
        low_m = (mime or "").lower()
        if low_m == "application/pdf":
            pages = estimate_pdf_pages(blk, payload, args)
            media_tokens += pages * DEFAULT_DOCUMENT_TOKENS
            pdf_blocks += 1
        elif low_m.startswith("image/") or not low_m:
            media_tokens += estimate_image_block_tokens(blk, payload)
            image_blocks += 1
        else:
            media_tokens += DEFAULT_BINARY_MEDIA_TOKENS
            other_media_blocks += 1

    def _process_string(raw_s: str, key_hint: str = "") -> None:
        nonlocal saw_base64_in_text
        if not raw_s:
            return
        work = raw_s
        if strip_system_reminder and "<system-reminder>" in work.lower():
            work = _regexes()["sys_rem"].sub("", work)
        if not work:
            return
        if not _might_contain_base64(work) and key_hint not in ("base64", "data", "blob"):
            if work.strip():
                text_parts.append(work)
            return

        stripped = work.strip()
        if _looks_like_standalone_base64(stripped):
            saw_base64_in_text = True
            _record_media(_mime_from_b64_bytes(stripped, ext), stripped, {})
            return

        rx = _regexes()

        def _repl_data_uri(m: Any) -> str:
            nonlocal saw_base64_in_text
            saw_base64_in_text = True
            _record_media(m.group(1).lower(), m.group(2), {})
            return "[media]"

        work = rx["data_uri"].sub(_repl_data_uri, work)

        def _repl_json_media(m: Any) -> str:
            nonlocal saw_base64_in_text
            saw_base64_in_text = True
            _record_media(m.group(1).lower(), m.group(2), {})
            return f'"{m.group(1)}":"[media]"'

        work = rx["json_media"].sub(_repl_json_media, work)

        def _repl_json_b64_key(m: Any) -> str:
            nonlocal saw_base64_in_text
            payload = m.group(2)
            saw_base64_in_text = True
            _record_media(_mime_from_b64_bytes(payload, ext), payload, {})
            return f'"{m.group(1)}":"[media]"'

        work = rx["json_b64_key"].sub(_repl_json_b64_key, work)

        def _repl_magic(m: Any) -> str:
            nonlocal saw_base64_in_text
            payload = m.group(0)
            head = _decode_b64_prefix(payload, max_b64_chars=512)
            is_valid_magic = (
                head.startswith(b"\x89PNG\r\n\x1a\n")
                or head.startswith(b"\xff\xd8\xff")
                or head[:6] in (b"GIF87a", b"GIF89a")
                or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
                or head.startswith(b"%PDF-")
            )
            if not is_valid_magic:
                return payload
            saw_base64_in_text = True
            _record_media(_mime_from_b64_bytes(payload, ext), payload, {})
            return "[media]"

        work = rx["magic_b64"].sub(_repl_magic, work)
        if work.strip():
            text_parts.append(work)

    def _walk(val: Any, key_hint: str = "") -> None:
        nonlocal saw_list_blocks, saw_tool_result_wrapper
        if val is None or isinstance(val, bool):
            return
        if isinstance(val, str):
            _process_string(val, key_hint=key_hint)
            return
        if isinstance(val, (int, float)):
            if not walk_attachment:
                text_parts.append(str(val))
            return
        if isinstance(val, list):
            if any(isinstance(x, Mapping) for x in val):
                saw_list_blocks = True
            for item in val:
                _walk(item, key_hint=key_hint)
            return
        if isinstance(val, Mapping):
            btype = str(val.get("type") or "").strip().lower()
            if btype == "tool_result" and "content" in val:
                saw_tool_result_wrapper = True
                _walk(val.get("content"))
                return
            if is_pdf_document_block(val):
                _record_media("application/pdf", _extract_b64_from_block(val), val)
                return
            if is_image_block(val):
                src = val.get("source") if isinstance(val.get("source"), Mapping) else {}
                robj = val.get("resource") if isinstance(val.get("resource"), Mapping) else {}
                mt = str(src.get("media_type") or val.get("media_type") or robj.get("mimeType") or "image/unknown").lower()
                _record_media(mt, _extract_b64_from_block(val), val)
                return
            if is_other_binary_media_block(val):
                robj = val.get("resource") if isinstance(val.get("resource"), Mapping) else {}
                mt = str(robj.get("mimeType") or btype or "application/octet-stream").lower()
                _record_media(mt, _extract_b64_from_block(val), val)
                return
            if btype in ("text", "input_text", "output_text") and isinstance(val.get("text"), str):
                _process_string(val["text"])
                return
            if isinstance(val.get("file"), Mapping):
                fobj = val["file"]
                if isinstance(fobj.get("base64"), str) and len(fobj["base64"]) >= 128:
                    saw_tool_result_wrapper = True
                    _record_media(_mime_from_b64_bytes(fobj["base64"], ext), fobj["base64"], fobj)
                    return
                if isinstance(fobj.get("content"), str):
                    saw_tool_result_wrapper = True
                    _process_string(fobj["content"])
                    return
            if "stdout" in val or "stderr" in val:
                for k in ("stdout", "stderr"):
                    if isinstance(val.get(k), str) and val[k]:
                        _process_string(val[k])
                return
            if walk_attachment:
                for k, v in val.items():
                    if k in _ATT_SKIP_KEYS:
                        continue
                    _walk(v, key_hint=str(k).lower())
                return
            for key in ("text", "content", "output", "result", "filenames"):
                if key in val:
                    _walk(val[key])
                    return
            import json  # noqa: PLC0415
            _process_string(json.dumps(val, ensure_ascii=False, sort_keys=True))
            return
        _process_string(str(val))

    _walk(value)

    clean_text = "\n".join(text_parts)
    text_tokens = estimate_tokens(clean_text) if clean_text.strip() else 0
    total_tokens = text_tokens + media_tokens
    media_blocks = image_blocks + pdf_blocks + other_media_blocks
    media_hash = _sha256_short("|".join(media_hashes)) if (compute_hashes and media_hashes) else ""
    return SizedContent(
        clean_text=clean_text,
        text_tokens=text_tokens,
        media_tokens=media_tokens,
        total_tokens=total_tokens,
        image_blocks=image_blocks,
        pdf_blocks=pdf_blocks,
        media_blocks=media_blocks,
        prevented_base64_tokens=prevented_b64,
        media_hash=media_hash,
        saw_list_blocks=saw_list_blocks,
        saw_tool_result_wrapper=saw_tool_result_wrapper,
        saw_base64_in_text=saw_base64_in_text,
    )


def estimate_host_billed_tokens(
    value: Any,
    *,
    ext: str = "",
    args: Optional[Mapping[str, Any]] = None,
    walk_attachment: bool = False,
) -> int:
    """Return host-billed token count for any tool result, attachment, or message."""
    return size_content(value, ext=ext, args=args, walk_attachment=walk_attachment).total_tokens


def has_base64_media(value: Any) -> bool:
    """True when value contains any media block or base64 media payload."""
    if isinstance(value, str) and not _might_contain_base64(value):
        return False
    return size_content(value).media_blocks > 0


def estimate_file_tokens(
    file_path: str,
    *,
    size_bytes: Optional[int] = None,
    content: Optional[str] = None,
) -> int:
    """Host-billed token estimate for a file on disk (never prices PNG/PDF as bytes/3.3)."""
    import os  # noqa: PLC0415
    ext = os.path.splitext(str(file_path or ""))[1].lower()
    if ext in _IMAGE_EXTS:
        try:
            with open(file_path, "rb") as fh:
                head = fh.read(65536)
            dims = decode_image_dimensions(head)
            if dims is not None:
                return image_tokens_from_dims(float(dims[0]), float(dims[1]))
        except OSError:
            pass
        return DEFAULT_IMAGE_TOKENS
    if ext in _PDF_EXTS:
        try:
            with open(file_path, "rb") as fh:
                head = fh.read(524288)
            if head.startswith(b"%PDF-"):
                found = len(_regexes()["pdf_page"].findall(head))
                if found > 0:
                    return min(MAX_PDF_PAGES_ESTIMATE, found) * DEFAULT_DOCUMENT_TOKENS
        except OSError:
            pass
        return DEFAULT_DOCUMENT_TOKENS
    if content is not None:
        return estimate_host_billed_tokens(content, ext=ext)
    if size_bytes is None:
        try:
            size_bytes = os.stat(file_path).st_size
        except OSError:
            return 0
    return estimate_tokens_from_bytes(int(size_bytes))
