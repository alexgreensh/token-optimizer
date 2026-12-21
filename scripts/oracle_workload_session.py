"""Single-pass session parser and Lever 2 heuristic read-planning analyzer
for scripts/oracle_workload.py.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import runpy
import sys
from typing import Any, Callable, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = Path(__file__).resolve().parent
_OPT_SCRIPTS_DIR = _REPO_ROOT / "skills" / "token-optimizer" / "scripts"

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_parse as _parse
    from scripts import oracle_workload_reads as _reads
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_workload_billing as _billing
    import oracle_workload_parse as _parse
    import oracle_workload_reads as _reads

_COMPACT_MOD = runpy.run_path(str(_OPT_SCRIPTS_DIR / "compact_markers.py"))
_compact_boundary_id = _COMPACT_MOD["compact_boundary_id"]
_should_invalidate_for_id = _COMPACT_MOD["should_invalidate_for_id"]
_context_management_totals = _COMPACT_MOD["context_management_totals"]

LARGE_READ_CHARS = 4000
NARROW_WINDOW_CALLS = 3
MIN_FULL_READ_LINES = 20
SMALL_EDIT_MAX_FRACTION = 0.25
POST_COMPACT_WINDOW_CALLS = 10


@dataclass
class CallRecord:
    index: int
    epoch_full: int
    epoch_any: int
    arrival_req_idx: Optional[int]
    tool_name: str
    safe_tool: str
    bash_family: Optional[str]
    tokens: int
    chars: int
    error: bool
    raw: str
    base_text: str
    reads: list[_reads.FileReadInfo]
    edits: list[_parse.FileEditInfo]
    search_info: Optional[_parse.SearchInfo]
    is_expand_debit: bool = False
    l3_spans: list[tuple[int, int]] = field(default_factory=list)
    l3_tokens: int = 0
    is_l4_reread: bool = False

    @property
    def read_info(self) -> Optional[_reads.FileReadInfo]:
        return self.reads[0] if len(self.reads) == 1 else None


@dataclass
class _PendingMultiCat:
    call_idx: int
    call_tokens: int
    batch_id: int
    info: _reads.MultiFileCatInfo
    resolved: bool = False


@dataclass
class SessionData:
    runtime: Optional[str] = None
    calls: list[CallRecord] = field(default_factory=list)
    requests: list[_billing.RequestRecord] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    failure_calls: Counter = field(default_factory=Counter)
    failure_tokens: Counter = field(default_factory=Counter)
    has_cache_read_field: bool = False
    has_cache_write_field: bool = False
    first_turn_context_tokens: Optional[int] = None
    has_prefix_metadata: bool = False
    epoch_boundary_kind: dict[int, str] = field(default_factory=dict)


def safe_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def span_saved_tokens(base_text: str, spans: list[tuple[int, int]], cap: int) -> int:
    if not spans or cap <= 0:
        return 0
    merged = _billing.merge_spans(spans, len(base_text))
    if not merged:
        return 0
    base_tok = _replay.estimate_billed(base_text)
    rem_tok = _replay.estimate_billed(_billing.remove_spans(base_text, merged))
    return min(cap, max(0, base_tok - rem_tok))


def apply_edit_invalidation(
    active_lines: dict[str, dict[int, str]],
    active_ranges: dict[str, set[tuple[int, int]]],
    invalidated_lines: dict[str, dict[int, tuple[str, str]]],
    file_key: str,
    full_file_lines: Optional[dict[str, list[str]]] = None,
) -> None:
    """Invalidate active cached lines for edited file(s) so later reads are NOT reusable."""
    keys = list(active_lines.keys()) if file_key == "*" else ([file_key] if file_key in active_lines else [])
    for fk in keys:
        inv = invalidated_lines.setdefault(fk, {})
        for ln_no, txt in active_lines.pop(fk, {}).items():
            prev = inv.get(ln_no)
            inv[ln_no] = (txt, "both" if (prev is not None and prev[1] in ("compaction", "both")) else "edit")
        active_ranges.pop(fk, None)
        if full_file_lines is not None:
            full_file_lines.pop(fk, None)
    if full_file_lines is not None and file_key == "*":
        full_file_lines.clear()


def apply_compaction_invalidation(
    active_lines: dict[str, dict[int, str]],
    active_ranges: dict[str, set[tuple[int, int]]],
    invalidated_lines: dict[str, dict[int, tuple[str, str]]],
    full_file_lines: dict[str, list[str]],
) -> None:
    """Invalidate all active cached lines at a compaction or eviction boundary."""
    for fk, line_map in list(active_lines.items()):
        inv = invalidated_lines.setdefault(fk, {})
        for ln_no, txt in line_map.items():
            inv[ln_no] = (txt, "compaction")
    for inv in invalidated_lines.values():
        for ln_no, (txt, reason) in list(inv.items()):
            if reason == "edit":
                inv[ln_no] = (txt, "both")
    active_lines.clear()
    active_ranges.clear()
    full_file_lines.clear()


def _contiguous_full_lines(ri: _reads.FileReadInfo) -> Optional[list[str]]:
    if not ri.is_full_file or not ri.lines or ri.lines[0][0] != 1:
        return None
    out: list[str] = []
    for idx, (ln_no, txt, _) in enumerate(ri.lines, 1):
        if ln_no != idx:
            return None
        out.append(txt)
    return out


def _resolve_multi_cat(
    mc: _reads.MultiFileCatInfo,
    full_file_lines: dict[str, list[str]],
) -> Optional[list[_reads.FileReadInfo]]:
    texts = [ln for ln, _ in mc.body_lines]
    fks = mc.file_keys
    n_files = len(fks)
    lo_idx, hi_idx = 0, n_files - 1
    lo_cur, hi_cur = 0, len(texts)
    resolved: dict[int, _reads.FileReadInfo] = {}

    def _make_ri(f_idx: int, start: int, end: int) -> _reads.FileReadInfo:
        fk = fks[f_idx]
        seg = mc.body_lines[start:end]
        lines = [(k + 1, txt, txt) for k, (txt, _) in enumerate(seg)]
        spans = [sp for _, sp in seg]
        lr = (1, len(lines)) if lines else None
        return _reads.FileReadInfo(fk, _parse.safe_ext(fk), True, lr, lines, spans, mc.span_in_body, mc.body_text)

    while lo_idx <= hi_idx:
        fl = full_file_lines.get(fks[lo_idx])
        if fl is not None and lo_cur + len(fl) <= hi_cur and texts[lo_cur:lo_cur + len(fl)] == fl:
            resolved[lo_idx] = _make_ri(lo_idx, lo_cur, lo_cur + len(fl))
            lo_cur += len(fl)
            lo_idx += 1
        else:
            break
    while hi_idx >= lo_idx:
        fl = full_file_lines.get(fks[hi_idx])
        if fl is not None and hi_cur - len(fl) >= lo_cur and texts[hi_cur - len(fl):hi_cur] == fl:
            resolved[hi_idx] = _make_ri(hi_idx, hi_cur - len(fl), hi_cur)
            hi_cur -= len(fl)
            hi_idx -= 1
        else:
            break
    if lo_idx == hi_idx and lo_cur < hi_cur:
        resolved[lo_idx] = _make_ri(lo_idx, lo_cur, hi_cur)
        lo_idx += 1
    if lo_idx > hi_idx and len(resolved) == n_files:
        return [resolved[i] for i in range(n_files)]
    return None


def _try_promote_pending_multicats(
    pending_mcs: list[_PendingMultiCat],
    reads: list[_reads.FileReadInfo],
    current_batch: int,
    active_lines: dict[str, dict[int, str]],
    active_ranges: dict[str, set[tuple[int, int]]],
    full_file_lines: dict[str, list[str]],
) -> None:
    if not pending_mcs or not reads:
        return
    for ri in reads:
        fk = ri.file_key
        fl = _contiguous_full_lines(ri)
        for pmc in pending_mcs:
            if pmc.resolved or pmc.batch_id >= current_batch:
                continue
            mc = pmc.info
            texts = [ln for ln, _ in mc.body_lines]
            if mc.file_keys[0] == fk:
                all_match = bool(ri.lines) and all(
                    1 <= ln_no <= len(texts) and texts[ln_no - 1] == txt
                    for ln_no, txt, _ in ri.lines
                )
                if all_match:
                    act = active_lines.setdefault(fk, {})
                    for ln_no, txt, _ in ri.lines:
                        act[ln_no] = txt
                    if fl is not None:
                        full_file_lines[fk] = fl
                        if ri.line_range is not None:
                            active_ranges.setdefault(fk, set()).add(ri.line_range)
                        if len(mc.file_keys) == 2 and len(fl) < len(texts):
                            fk2, rem = mc.file_keys[1], texts[len(fl):]
                            act2 = active_lines.setdefault(fk2, {})
                            for k, txt in enumerate(rem, 1):
                                act2[k] = txt
                            full_file_lines[fk2] = rem
                            active_ranges.setdefault(fk2, set()).add((1, len(rem)))
                            pmc.resolved = True
            elif fl is not None and mc.file_keys[-1] == fk and len(fl) <= len(texts) and texts[-len(fl):] == fl:
                act = active_lines.setdefault(fk, {})
                for k, txt in enumerate(fl, 1):
                    act[k] = txt
                full_file_lines[fk] = fl
                if ri.line_range is not None:
                    active_ranges.setdefault(fk, set()).add(ri.line_range)
                if len(mc.file_keys) == 2 and len(fl) < len(texts):
                    fk0, pre = mc.file_keys[0], texts[:-len(fl)]
                    act0 = active_lines.setdefault(fk0, {})
                    for k, txt in enumerate(pre, 1):
                        act0[k] = txt
                    full_file_lines[fk0] = pre
                    active_ranges.setdefault(fk0, set()).add((1, len(pre)))
                    pmc.resolved = True


def _extract_claude_usage(usage: dict) -> tuple[Optional[int], Optional[int], Optional[int], Optional[int], Optional[int], Optional[int]]:
    inp = safe_int(usage.get("input_tokens"))
    cr = safe_int(usage.get("cache_read_input_tokens"))
    out_t = safe_int(usage.get("output_tokens"))
    cc_total = safe_int(usage.get("cache_creation_input_tokens"))
    cdict = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else None
    cw5_exp = safe_int(cdict.get("ephemeral_5m_input_tokens")) if cdict else None
    cw1_exp = safe_int(cdict.get("ephemeral_1h_input_tokens")) if cdict else None
    if cw5_exp is not None or cw1_exp is not None:
        w5, w1 = cw5_exp or 0, cw1_exp or 0
        unsplit = max(0, (cc_total or 0) - w5 - w1) if cc_total is not None else 0
        return inp, cr, w5 + unsplit, w1, unsplit, out_t
    if cc_total is not None:
        return inp, cr, cc_total, 0, cc_total, out_t
    return inp, cr, None, None, None, out_t


def parse_session(
    path: Path,
    edit_invalidator: Callable[..., None] = apply_edit_invalidation,
    observer: Any = None,
) -> SessionData:
    """Single-pass parse of one Claude Code or Codex JSONL transcript."""
    session = SessionData()
    pending: dict[str, Any] = {}
    call_batches: dict[str, int] = {}
    number, epoch_full, epoch_any, session_cwd = 0, 0, 0, ""
    current_batch_id = 0
    saw_result_since_start = True
    last_start_req_id: Optional[str] = None

    cm_seen: list[str] = []
    cm_watermark = [0, 0, 0]
    pending_claude_compact = False
    prev_codex_compacted = False
    after_full_compact_pending = False

    active_lines: dict[str, dict[int, str]] = {}
    active_ranges: dict[str, set[tuple[int, int]]] = {}
    invalidated_lines: dict[str, dict[int, tuple[str, str]]] = {}
    full_file_lines: dict[str, list[str]] = {}
    pending_batch_items: list[tuple[int, list[tuple[str, int, str]], list[tuple[str, tuple[int, int]]], dict[str, list[str]]]] = []
    pending_multi_cats: list[_PendingMultiCat] = []

    files_read_so_far: set[str] = set()
    prior_full_files: set[str] = set()
    prior_full_unrecovered: set[str] = set()
    prior_evict_unrecovered: set[str] = set()
    post_compact_remaining = 0
    in_post_full_compact = False

    prefix_hashes: set[str] = set()
    current_prefix_tokens = 0
    obs_ctx: dict[str, int] = {"prefix": 0, "injections": 0, "user": 0, "assistant_text": 0, "tool_calls": 0, "tool_results": 0}
    claude_req_map: dict[str, _billing.RequestRecord] = {}
    claude_req_has_cr: dict[str, bool] = {}
    claude_req_has_cw: dict[str, bool] = {}
    claude_anon = [0]
    codex_model = ""
    codex_last_sig: Optional[tuple[int, int, int]] = None
    codex_fallback_turns = 0
    codex_in_batch = False

    def _flush_batches_before(target_batch: int) -> None:
        keep = []
        for b_id, line_entries, range_entries, full_entries in pending_batch_items:
            if b_id < target_batch:
                for fk, ln_no, txt in line_entries:
                    active_lines.setdefault(fk, {})[ln_no] = txt
                    inv_map = invalidated_lines.get(fk)
                    if inv_map and ln_no in inv_map:
                        del inv_map[ln_no]
                for fk, lr in range_entries:
                    active_ranges.setdefault(fk, set()).add(lr)
                for fk, fl in full_entries.items():
                    full_file_lines[fk] = fl
            else:
                keep.append((b_id, line_entries, range_entries, full_entries))
        pending_batch_items[:] = keep

    def _same_batch_lookup(target_batch: int) -> dict[str, dict[int, str]]:
        out: dict[str, dict[int, str]] = {}
        for b_id, line_entries, _, _ in pending_batch_items:
            if b_id == target_batch:
                for fk, ln_no, txt in line_entries:
                    out.setdefault(fk, {})[ln_no] = txt
        return out

    def _on_boundary(btype: str) -> None:
        nonlocal epoch_full, epoch_any, post_compact_remaining, prior_full_files
        nonlocal prior_full_unrecovered, prior_evict_unrecovered, in_post_full_compact, after_full_compact_pending
        is_full = btype == "full_compaction"
        session.epoch_boundary_kind[epoch_any] = "full_compaction" if is_full else "partial_eviction"
        epoch_any += 1
        session.counts[f"btype_{btype}"] += 1
        _flush_batches_before(current_batch_id + 1)
        apply_compaction_invalidation(active_lines, active_ranges, invalidated_lines, full_file_lines)
        pending_multi_cats[:] = [p for p in pending_multi_cats if p.resolved]
        if is_full:
            epoch_full += 1
            session.counts["compactions"] += 1
            session.counts["full_compactions"] += 1
            prior_full_files = set(files_read_so_far)
            prior_full_unrecovered = set(files_read_so_far)
            post_compact_remaining = POST_COMPACT_WINDOW_CALLS
            in_post_full_compact = True
            after_full_compact_pending = True
            for k in ("injections", "user", "assistant_text", "tool_calls", "tool_results"):
                obs_ctx[k] = 0
        else:
            session.counts["partial_evictions"] += 1
            prior_evict_unrecovered = set(files_read_so_far)
        if observer is not None and hasattr(observer, "on_boundary"):
            observer.on_boundary(btype, epoch_full, epoch_any)

    with _replay.checked(path).open(encoding="utf-8-sig") as handle:
        for line_no, raw_line in enumerate(handle, 1):
            if not raw_line.strip():
                continue
            row = json.loads(raw_line)
            if not isinstance(row, dict):
                continue

            if isinstance(row.get("cwd"), str) and row["cwd"]:
                session_cwd = row["cwd"]
            payload_obj = row.get("payload") if isinstance(row.get("payload"), dict) else None
            if payload_obj:
                if isinstance(payload_obj.get("cwd"), str) and payload_obj["cwd"]:
                    session_cwd = payload_obj["cwd"]
                for mk in ("model", "model_name"):
                    if isinstance(payload_obj.get(mk), str) and payload_obj[mk]:
                        codex_model = payload_obj[mk]

            if observer is not None and hasattr(observer, "on_row"):
                observer.on_row(row, raw_line, line_no, session_cwd)

            pfx_tok, inj_tok = _parse.extract_prefix_and_injections(row, prefix_hashes)
            if pfx_tok > 0:
                current_prefix_tokens += pfx_tok
                obs_ctx["prefix"] += pfx_tok
                session.counts["prefix_tokens"] += pfx_tok
                session.has_prefix_metadata = True
            if inj_tok > 0:
                obs_ctx["injections"] += inj_tok
                session.counts["later_injection_tokens"] += inj_tok

            rtype = row.get("type")
            if rtype == "compacted" or (rtype == "event_msg" and payload_obj and payload_obj.get("type") == "context_compacted"):
                is_comp_rec = rtype == "compacted"
                if is_comp_rec or not prev_codex_compacted:
                    _on_boundary("full_compaction")
                prev_codex_compacted = is_comp_rec
                session.runtime = session.runtime or "codex"
                continue
            prev_codex_compacted = False

            bid = _compact_boundary_id(raw_line.encode("utf-8", errors="replace"), f"L{line_no}")
            if bid is not None:
                new_ids: list[str] = []
                if _should_invalidate_for_id(bid, cm_seen, new_ids, cm_watermark):
                    cm_seen.extend(new_ids)
                    if rtype == "system" and row.get("subtype") == "microcompact_boundary":
                        _on_boundary("microcompact")
                    elif bid.startswith("cm:"):
                        ccut, cuses, ctok = _context_management_totals(row)
                        btype = "client_cut_tool_uses" if (ccut > 0 and cuses == 0 and ctok == 0) else "context_edit_clear_tool_uses"
                        _on_boundary(btype)
                    else:
                        is_summary_only = bool(row.get("isCompactSummary") is True and rtype != "system")
                        if is_summary_only and pending_claude_compact:
                            pending_claude_compact = False
                        else:
                            _on_boundary("full_compaction")
                            pending_claude_compact = rtype == "system" and row.get("subtype") == "compact_boundary"
                        if is_summary_only and isinstance(row.get("message"), dict):
                            obs_ctx["injections"] += _replay.estimate_billed(row["message"].get("content", ""))

            if rtype == "user" and isinstance(row.get("message"), dict) and row.get("isCompactSummary") is not True:
                ucontent = row["message"].get("content")
                if isinstance(ucontent, str) and ucontent:
                    clean_u, rem_u = _parse.split_embedded_reminders(ucontent)
                    obs_ctx["user"] += _replay.estimate_billed(clean_u)
                    obs_ctx["injections"] += _replay.estimate_billed(rem_u)
                elif isinstance(ucontent, list):
                    for blk in ucontent:
                        if not isinstance(blk, dict):
                            continue
                        if blk.get("type") == "text":
                            clean_u, rem_u = _parse.split_embedded_reminders(str(blk.get("text") or ""))
                            obs_ctx["user"] += _replay.estimate_billed(clean_u)
                            obs_ctx["injections"] += _replay.estimate_billed(rem_u)
                        elif _replay.is_media_block(blk):
                            obs_ctx["user"] += _replay.estimate_billed(blk)

            if rtype == "assistant":
                session.runtime = session.runtime or "claude"
                msg = row.get("message") if isinstance(row.get("message"), dict) else {}
                req_id = row.get("requestId") or msg.get("id")
                if not isinstance(req_id, str) or not req_id:
                    claude_anon[0] += 1
                    req_id = f"__anon_{claude_anon[0]}"
                if req_id not in claude_req_map:
                    raw_model = str(msg.get("model") or "")
                    rec = _billing.RequestRecord(
                        req_index=len(session.requests), runtime="claude",
                        raw_model=raw_model, safe_model=_parse.safe_model_name(raw_model),
                        has_usage=False, fresh_input=0, raw_input=0, cache_read=0,
                        cache_write_5m=0, cache_write_1h=0, cache_write_unsplit=0,
                        output=0, reasoning_output=0,
                        epoch_full=epoch_full, epoch_any=epoch_any,
                        after_full_compaction=after_full_compact_pending,
                        prefix_tokens=current_prefix_tokens, observed_ctx=dict(obs_ctx),
                    )
                    after_full_compact_pending = False
                    claude_req_map[req_id] = rec
                    claude_req_has_cr[req_id] = False
                    claude_req_has_cw[req_id] = False
                    session.requests.append(rec)
                    if observer is not None and hasattr(observer, "on_request_created"):
                        observer.on_request_created(rec, row, pending)
                rec = claude_req_map[req_id]
                if not rec.raw_model and isinstance(msg.get("model"), str) and msg["model"]:
                    rec.raw_model = msg["model"]
                    rec.safe_model = _parse.safe_model_name(rec.raw_model)
                usage = msg.get("usage")
                if isinstance(usage, dict) and usage:
                    inp, cr, cw5, cw1, cw_uns, out_t = _extract_claude_usage(usage)
                    if any(v is not None for v in (inp, cr, cw5, cw1, out_t)):
                        rec.has_usage = True
                    if inp is not None:
                        rec.fresh_input = max(rec.fresh_input, inp)
                        rec.raw_input = max(rec.raw_input, inp)
                    if cr is not None:
                        rec.cache_read = max(rec.cache_read, cr)
                        claude_req_has_cr[req_id] = True
                    if cw5 is not None or cw1 is not None:
                        rec.cache_write_5m = max(rec.cache_write_5m, cw5 or 0)
                        rec.cache_write_1h = max(rec.cache_write_1h, cw1 or 0)
                        rec.cache_write_unsplit = max(rec.cache_write_unsplit, cw_uns or 0)
                        claude_req_has_cw[req_id] = True
                    if out_t is not None:
                        rec.output = max(rec.output, out_t)
                    if observer is not None and hasattr(observer, "on_request_updated"):
                        observer.on_request_updated(rec, row, pending)
                acontent = msg.get("content")
                if isinstance(acontent, list):
                    for blk in acontent:
                        if not isinstance(blk, dict):
                            continue
                        bkind = blk.get("type")
                        if bkind == "text" and isinstance(blk.get("text"), str):
                            obs_ctx["assistant_text"] += _replay.estimate_billed(blk["text"])
                        elif bkind == "tool_use":
                            obs_ctx["tool_calls"] += _replay.estimate_billed(blk.get("input", {}))

            elif rtype == "event_msg" and payload_obj and payload_obj.get("type") == "token_count":
                session.runtime = session.runtime or "codex"
                info = payload_obj.get("info") if isinstance(payload_obj.get("info"), dict) else None
                if info:
                    tot = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else None
                    last = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
                    sig = (
                        (safe_int(tot.get("input_tokens")) or 0, safe_int(tot.get("cached_input_tokens")) or 0, safe_int(tot.get("output_tokens")) or 0)
                        if tot else None
                    )
                    if sig is None or sig != codex_last_sig:
                        if last:
                            raw_in = safe_int(last.get("input_tokens")) or 0
                            cr_v = safe_int(last.get("cached_input_tokens")) or 0
                            out_v = safe_int(last.get("output_tokens")) or 0
                            reas_v = safe_int(last.get("reasoning_output_tokens")) or 0
                            has_cr = "cached_input_tokens" in last
                        elif tot and sig is not None:
                            prev = codex_last_sig or (0, 0, 0)
                            raw_in, cr_v, out_v, reas_v = max(0, sig[0] - prev[0]), max(0, sig[1] - prev[1]), max(0, sig[2] - prev[2]), 0
                            has_cr = "cached_input_tokens" in tot
                        else:
                            raw_in, cr_v, out_v, reas_v, has_cr = 0, 0, 0, 0, False
                        codex_last_sig = sig
                        if has_cr:
                            session.has_cache_read_field = True
                        rec = _billing.RequestRecord(
                            req_index=len(session.requests), runtime="codex",
                            raw_model=codex_model, safe_model=_parse.safe_model_name(codex_model),
                            has_usage=True, fresh_input=max(0, raw_in - cr_v), raw_input=raw_in,
                            cache_read=cr_v, cache_write_5m=0, cache_write_1h=0, cache_write_unsplit=0,
                            output=out_v, reasoning_output=reas_v,
                            epoch_full=epoch_full, epoch_any=epoch_any,
                            after_full_compaction=after_full_compact_pending,
                            prefix_tokens=current_prefix_tokens, observed_ctx=dict(obs_ctx),
                        )
                        after_full_compact_pending = False
                        session.requests.append(rec)
                        if observer is not None and hasattr(observer, "on_request_created"):
                            observer.on_request_created(rec, row, pending)

            elif rtype == "response_item" and payload_obj:
                session.runtime = session.runtime or "codex"
                ptype = payload_obj.get("type")
                if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                    if not codex_in_batch:
                        codex_fallback_turns += 1
                        codex_in_batch = True
                    obs_ctx["tool_calls"] += _replay.estimate_billed(payload_obj.get("arguments") or payload_obj.get("input") or "")
                elif ptype in ("function_call_output", "custom_tool_call_output"):
                    codex_in_batch = False
                elif ptype == "message":
                    role = payload_obj.get("role")
                    msized = _replay.size_content(payload_obj.get("content", ""))
                    if role == "assistant":
                        codex_fallback_turns += 1
                        codex_in_batch = False
                        obs_ctx["assistant_text"] += msized.total_tokens
                    elif role == "user" and not msized.clean_text.strip().startswith(_parse._INJECTED_CODEX_PREFIXES):
                        obs_ctx["user"] += msized.total_tokens

            row_req_id = row.get("requestId") if isinstance(row.get("requestId"), str) else None
            for host, block in _replay.blocks(row):
                kind = block.get("type")
                start = kind in ("tool_use", "function_call", "custom_tool_call", "local_shell_call")
                if not start and kind not in ("tool_result", "function_call_output", "custom_tool_call_output"):
                    continue
                if session.runtime and session.runtime != host:
                    raise ValueError("mixed runtime")
                session.runtime = host
                key = block.get("id" if start else "tool_use_id") if host == "claude" else (block.get("call_id") or block.get("id"))
                if not isinstance(key, str) or not key:
                    raise ValueError("missing id")
                if start:
                    if key in pending:
                        raise ValueError("ambiguous id")
                    name, args = (block["name"], block.get("input", {})) if host == "claude" else _replay.codex_input(block)
                    if not isinstance(name, str) or not name or not isinstance(args, dict):
                        raise ValueError("invalid call")
                    if saw_result_since_start or (row_req_id and last_start_req_id and row_req_id != last_start_req_id):
                        current_batch_id += 1
                        saw_result_since_start = False
                    last_start_req_id = row_req_id
                    number += 1
                    pending[key] = _replay.Call(number, key, name, args)
                    call_batches[key] = current_batch_id
                    pending_claude_compact = False
                    if observer is not None and hasattr(observer, "on_tool_start"):
                        observer.on_tool_start(host, key, name, args, current_batch_id, row)
                else:
                    call = pending.pop(key, None)
                    if call is None:
                        session.counts["orphan_results"] += 1
                        continue
                    b_id = call_batches.pop(key, current_batch_id)
                    saw_result_since_start = True
                    call.result = block.get("content", "") if host == "claude" else block.get("output", "")
                    call.error = bool(block.get("is_error") or block.get("isError"))
                    pending_claude_compact = False
                    _flush_batches_before(b_id)

                    res_ext = ""
                    if isinstance(call.args, dict):
                        fp_arg = call.args.get("file_path") or call.args.get("path")
                        if isinstance(fp_arg, str) and fp_arg:
                            res_ext = Path(fp_arg).suffix.lower()
                    sized_res = _replay.size_content(
                        call.result,
                        ext=res_ext,
                        args=call.args if isinstance(call.args, dict) else None,
                    )
                    raw = sized_res.clean_text
                    call_tokens, call_chars = sized_res.total_tokens, len(raw)
                    clean_res, rem_res = _parse.strip_system_reminder(raw)
                    obs_ctx["tool_results"] += (
                        (_replay.estimate(clean_res) if clean_res.strip() else 0) + sized_res.media_tokens
                    )
                    if rem_res:
                        obs_ctx["injections"] += _replay.estimate_billed(rem_res.strip())

                    read_ex = _reads.extract_file_reads(call, raw, session_cwd)
                    edits = [] if read_ex.nonzero_exit else _parse.extract_edits(call, session_cwd)
                    search_info = None if read_ex.nonzero_exit else _parse.analyze_search_output(call, raw, session_cwd)
                    is_expand = _parse.is_expand_command(call)

                    reads = list(read_ex.reads)
                    if read_ex.multi_cat is not None:
                        resolved_mc = _resolve_multi_cat(read_ex.multi_cat, full_file_lines)
                        if resolved_mc is not None:
                            reads = resolved_mc
                        else:
                            pending_multi_cats.append(_PendingMultiCat(len(session.calls), call_tokens, b_id, read_ex.multi_cat))
                    elif reads:
                        _try_promote_pending_multicats(pending_multi_cats, reads, b_id, active_lines, active_ranges, full_file_lines)

                    if read_ex.is_read_candidate:
                        session.counts["cand_read_calls"] += 1
                        session.counts["cand_read_tokens"] += call_tokens
                        if reads:
                            session.counts["mapped_read_calls"] += 1
                            session.counts["mapped_read_tokens"] += call_tokens
                        elif read_ex.multi_cat is None:
                            reason = read_ex.failure_reason or "unmapped_other"
                            session.counts["unmapped_read_calls"] += 1
                            session.counts["unmapped_read_tokens"] += call_tokens
                            session.failure_calls[reason] += 1
                            session.failure_tokens[reason] += call_tokens

                    base_text = raw
                    if reads and reads[0].span_in_body and reads[0].body_text is not None:
                        base_text = reads[0].body_text
                    elif search_info and search_info.span_in_body and search_info.body_text is not None:
                        base_text = search_info.body_text

                    call_idx = len(session.calls)
                    rec_call = CallRecord(
                        index=call_idx, epoch_full=epoch_full, epoch_any=epoch_any,
                        arrival_req_idx=len(session.requests), tool_name=call.name,
                        safe_tool=_parse.safe_tool_name(call.name),
                        bash_family=_parse.extract_bash_family(call.args.get("command", "")) if call.name == "Bash" else None,
                        tokens=call_tokens, chars=call_chars, error=call.error or read_ex.nonzero_exit,
                        raw=raw, base_text=base_text, reads=reads, edits=edits,
                        search_info=search_info, is_expand_debit=is_expand,
                    )
                    session.calls.append(rec_call)
                    if observer is not None and hasattr(observer, "on_tool_result"):
                        observer.on_tool_result(host, key, call, raw, rec_call, b_id, row)

                    read_fks = {ri.file_key for ri in reads}
                    if in_post_full_compact:
                        session.counts["post_compaction_total_calls"] += 1
                        hit_full = read_fks & prior_full_unrecovered
                        if hit_full:
                            session.counts["rereads_after_full_compaction"] += 1
                            session.counts["reread_tokens_after_full_compaction"] += call_tokens
                            prior_full_unrecovered -= hit_full
                    if post_compact_remaining > 0:
                        post_compact_remaining -= 1
                        if read_fks & prior_full_files:
                            session.counts["post_compact_rereads"] += 1
                            session.counts["post_compact_reread_tokens"] += call_tokens
                            rec_call.is_l4_reread = True
                    hit_evict = read_fks & prior_evict_unrecovered
                    if hit_evict:
                        session.counts["rereads_after_partial_eviction"] += 1
                        session.counts["reread_tokens_after_partial_eviction"] += call_tokens
                        prior_evict_unrecovered -= hit_evict

                    same_batch_map = _same_batch_lookup(b_id)
                    matched_spans: list[tuple[int, int]] = []
                    same_batch_spans: list[tuple[int, int]] = []
                    blocked_spans: dict[str, list[tuple[int, int]]] = {"edit": [], "compaction": [], "both": []}
                    all_reads_exact = bool(reads)
                    from_search_only = not reads and bool(search_info and search_info.numbered_lines)
                    new_line_entries: list[tuple[str, int, str]] = []
                    new_range_entries: list[tuple[str, tuple[int, int]]] = []
                    new_full_entries: dict[str, list[str]] = {}

                    for ri in reads:
                        fk = ri.file_key
                        act, inv, sb = active_lines.get(fk, {}), invalidated_lines.get(fk, {}), same_batch_map.get(fk, {})
                        ri_matched = 0
                        for (ln_no, txt, _), sp in zip(ri.lines, ri.line_spans):
                            if act.get(ln_no) == txt:
                                matched_spans.append(sp)
                                ri_matched += 1
                            elif sb.get(ln_no) == txt:
                                same_batch_spans.append(sp)
                            else:
                                inv_e = inv.get(ln_no)
                                if inv_e is not None and inv_e[0] == txt:
                                    blocked_spans[inv_e[1]].append(sp)
                            new_line_entries.append((fk, ln_no, txt))
                        if not (ri.lines and ri_matched == len(ri.lines) and ri.line_range is not None and ri.line_range in active_ranges.get(fk, set())):
                            all_reads_exact = False
                        if ri.line_range is not None:
                            new_range_entries.append((fk, ri.line_range))
                        fl = _contiguous_full_lines(ri)
                        if fl is not None:
                            new_full_entries[fk] = fl
                        files_read_so_far.add(fk)

                    if from_search_only and search_info:
                        session.counts["search_numbered_calls"] += 1
                        session.counts["search_numbered_lines"] += len(search_info.numbered_lines)
                        for fk, ln_no, txt, _, sp in search_info.numbered_lines:
                            act, inv, sb = active_lines.get(fk, {}), invalidated_lines.get(fk, {}), same_batch_map.get(fk, {})
                            if act.get(ln_no) == txt:
                                matched_spans.append(sp)
                            elif sb.get(ln_no) == txt:
                                same_batch_spans.append(sp)
                            else:
                                inv_e = inv.get(ln_no)
                                if inv_e is not None and inv_e[0] == txt:
                                    blocked_spans[inv_e[1]].append(sp)
                            new_line_entries.append((fk, ln_no, txt))

                    if matched_spans:
                        reused = span_saved_tokens(base_text, matched_spans, call_tokens)
                        if reused > 0:
                            rec_call.l3_spans = matched_spans
                            rec_call.l3_tokens = reused
                            kind_tag = "l3_exact" if (bool(reads) and len(reads) == 1 and all_reads_exact) else "l3_partial"
                            session.counts[f"{kind_tag}_calls"] += 1
                            session.counts[f"{kind_tag}_tokens"] += reused
                            if from_search_only:
                                session.counts["l3_search_calls"] += 1
                                session.counts["l3_search_tokens"] += reused
                    elif same_batch_spans:
                        sb_tok = span_saved_tokens(base_text, same_batch_spans, call_tokens)
                        if sb_tok > 0:
                            session.counts["l3_same_batch_calls"] += 1
                            session.counts["l3_same_batch_tokens"] += sb_tok

                    for reason, tag in (("edit", "l3_blk_edit"), ("compaction", "l3_blk_compact"), ("both", "l3_blk_both")):
                        if blocked_spans[reason]:
                            btok = span_saved_tokens(base_text, blocked_spans[reason], call_tokens)
                            if btok > 0:
                                session.counts[f"{tag}_calls"] += 1
                                session.counts[f"{tag}_tokens"] += btok

                    if new_line_entries or new_range_entries or new_full_entries:
                        pending_batch_items.append((b_id, new_line_entries, new_range_entries, new_full_entries))

                    for ed in edits:
                        _flush_batches_before(b_id + 1)
                        edit_invalidator(active_lines, active_ranges, invalidated_lines, ed.file_key, full_file_lines)
                        pending_multi_cats[:] = [
                            p for p in pending_multi_cats
                            if p.resolved or (ed.file_key != "*" and ed.file_key not in p.info.file_keys)
                        ]

    for pmc in pending_multi_cats:
        if pmc.resolved:
            session.counts["mapped_read_calls"] += 1
            session.counts["mapped_read_tokens"] += pmc.call_tokens
        else:
            session.counts["unmapped_read_calls"] += 1
            session.counts["unmapped_read_tokens"] += pmc.call_tokens
            session.failure_calls["multi_file_ambiguous"] += 1
            session.failure_tokens["multi_file_ambiguous"] += pmc.call_tokens

    if pending:
        session.counts["orphan_calls"] += len(pending)

    if session.requests:
        session.counts["api_requests"] = len(session.requests)
        if any(claude_req_has_cr.values()):
            session.has_cache_read_field = True
        if any(claude_req_has_cw.values()):
            session.has_cache_write_field = True
        for rec in session.requests:
            if rec.has_usage:
                session.counts["requests_with_usage"] += 1
                session.counts["usage_input"] += rec.raw_input
                session.counts["usage_fresh_input"] += rec.fresh_input
                session.counts["usage_output"] += rec.output
                session.counts["usage_cache_read"] += rec.cache_read
                session.counts["usage_cache_write"] += rec.cache_write_total
                session.counts["usage_cache_write_5m"] += rec.cache_write_5m
                session.counts["usage_cache_write_1h"] += rec.cache_write_1h
                if session.first_turn_context_tokens is None and rec.full_input > 0:
                    session.first_turn_context_tokens = rec.full_input
    elif codex_fallback_turns:
        session.counts["api_requests"] = codex_fallback_turns
    if observer is not None and hasattr(observer, "on_session_end"):
        observer.on_session_end(session, pending)
    return session


def _match_edit_lines(read_info: _reads.FileReadInfo, old_lines: list[str]) -> tuple[set[int], int]:
    if not old_lines or not read_info.lines:
        return set(), len(old_lines)
    haystack = [txt for _, txt, _ in read_info.lines]
    line_nos = [ln_no for ln_no, _, _ in read_info.lines]
    m = len(old_lines)
    for i in range(len(haystack) - m + 1):
        if haystack[i:i + m] == old_lines:
            return set(line_nos[i:i + m]), m
    targets = {ln.strip() for ln in old_lines if ln.strip()}
    matched = {ln_no for ln_no, txt, _ in read_info.lines if txt.strip() in targets}
    return (matched, min(len(old_lines), len(matched))) if matched else (set(), len(old_lines))


def compute_lever_2(
    calls: list[CallRecord],
) -> tuple[Counter, dict[int, int], dict[int, int], dict[int, list[tuple[int, int]]]]:
    """Compute Lever 2 (heuristic read planning) counts, pools, avoidables, and exact spans.

    Disjoint read ranges NEVER qualify as oversized-then-narrower.
    """
    counts: Counter = Counter()
    pool_by_call: dict[int, int] = {}
    avoid_by_call: dict[int, int] = {}
    spans_by_call: dict[int, list[tuple[int, int]]] = {}
    n = len(calls)

    for i, c in enumerate(calls):
        if not c.error and c.chars >= LARGE_READ_CHARS:
            ri = c.read_info
            is_search = ri is None and bool(c.search_info and c.search_info.is_search and c.search_info.target_files)
            cand_files = {ri.file_key} if ri else (set(c.search_info.target_files) if is_search else set())
            if cand_files:
                init_line_nos = {ln_no for ln_no, _, _ in ri.lines} if ri else set()
                search_lines_by_file: dict[str, set[int]] = {}
                if is_search and c.search_info and c.search_info.numbered_lines:
                    for fk, ln_no, _, _, _ in c.search_info.numbered_lines:
                        search_lines_by_file.setdefault(fk, set()).add(ln_no)
                for j in range(i + 1, min(n, i + 1 + NARROW_WINDOW_CALLS)):
                    nxt = calls[j]
                    if nxt.epoch_full != c.epoch_full:
                        break
                    nxt_ri = nxt.read_info
                    if not nxt_ri or nxt_ri.file_key not in cand_files:
                        continue
                    nxt_line_nos = {ln_no for ln_no, _, _ in nxt_ri.lines}
                    if is_search:
                        hit_nos = search_lines_by_file.get(nxt_ri.file_key)
                        if hit_nos is not None:
                            narrower = bool(nxt_line_nos & hit_nos) and ((not nxt_ri.is_full_file) or (nxt.chars < c.chars))
                        else:
                            narrower = (not nxt_ri.is_full_file) or (nxt.chars < c.chars)
                    else:
                        narrower = bool(init_line_nos) and bool(nxt_line_nos) and nxt_line_nos.issubset(init_line_nos) and len(nxt_line_nos) < len(init_line_nos)
                    if narrower:
                        excess = max(0, c.tokens - nxt.tokens)
                        counts["l2_over_calls"] += 1
                        counts["l2_over_tokens"] += c.tokens
                        counts["l2_over_excess"] += excess
                        pool_by_call[i] = c.tokens
                        avoid_by_call[i] = max(avoid_by_call.get(i, 0), excess)
                        if ri is not None and ri.line_spans:
                            outside = [sp for (ln_no, _, _), sp in zip(ri.lines, ri.line_spans) if ln_no not in nxt_line_nos]
                            spans_by_call.setdefault(i, []).extend(outside)
                        break

        ri = c.read_info
        if ri and ri.is_full_file and len(ri.lines) >= MIN_FULL_READ_LINES:
            fk, total_lines = ri.file_key, len(ri.lines)
            matched_nos: set[int] = set()
            fallback_count, saw_edit = 0, False
            for j in range(i + 1, n):
                nxt = calls[j]
                if nxt.epoch_full != c.epoch_full or (nxt.read_info and nxt.read_info.file_key == fk and nxt.read_info.is_full_file):
                    break
                overwrite = False
                for ed in nxt.edits:
                    if ed.file_key != fk:
                        continue
                    if ed.old_lines is None:
                        overwrite = True
                        break
                    if ed.old_lines:
                        saw_edit = True
                        m_nos, fb = _match_edit_lines(ri, ed.old_lines)
                        if m_nos:
                            matched_nos.update(m_nos)
                        else:
                            fallback_count += fb
                if overwrite:
                    break
            if saw_edit:
                ref = len(matched_nos) + fallback_count
                if 0 < ref and (ref / total_lines) <= SMALL_EDIT_MAX_FRACTION:
                    if matched_nos and fallback_count == 0:
                        unref_spans = [sp for (ln_no, _, _), sp in zip(ri.lines, ri.line_spans) if ln_no not in matched_nos]
                        unref_raw = [raw_ln for ln_no, _, raw_ln in ri.lines if ln_no not in matched_nos]
                        unref_tok = min(c.tokens, _replay.estimate_billed("\n".join(unref_raw))) if unref_raw else 0
                        spans_by_call.setdefault(i, []).extend(unref_spans)
                    else:
                        unref_tok = round(c.tokens * (1.0 - min(1.0, ref / total_lines)))
                    counts["l2_edit_calls"] += 1
                    counts["l2_edit_tokens"] += c.tokens
                    counts["l2_edit_unref"] += unref_tok
                    pool_by_call[i] = c.tokens
                    avoid_by_call[i] = max(avoid_by_call.get(i, 0), unref_tok)

    return counts, pool_by_call, avoid_by_call, spans_by_call
