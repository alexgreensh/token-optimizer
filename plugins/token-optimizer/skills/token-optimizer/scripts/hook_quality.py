"""Canonical measure-free quality reducer, scorer, and incremental cache state machine.

Implements the exact canonical scoring equations from ``_measure/quality_archive.py``
and ``_measure/audit.py`` without importing ``measure.py``:
  - Single-pass JSONL parser combining quality signals + status telemetry with
    anchored mid-window incremental state (dev, ino, offset, 4 KB SHA-256)
    and a lossless bounded raw-line memo.
  - Exact ``compute_quality_score`` (ResourceHealth 5/7 fill + 2/7 waste with
    ``_measure/quality_continuity.continuity``, MRCR curves, rolling windows,
    S/A/B/C/D/F grades, and unmeasured ``last_measured_score`` preservation).
  - Compaction deduplication (``_recent_compact_boundary``, ``_settled_compactions``,
    ``_COMPACT_BUMP_WINDOW_S``) and per-session warning cooldowns.
Python 3.9 compatible, stdlib-only (+ small pure helpers).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import hook_context
import hook_quality_score

_COMPACT_BUMP_WINDOW_S = 60
_COMPACT_BOUNDARY_FRESH_S = 120
_COMPACT_TAIL_BYTES = 4 << 20
_COMPACT_MARK = b"compact_boundary"
_ANCHOR_BYTES = 4096
_MAX_LINE_BYTES = 16 * 1024 * 1024
_NUDGE_SESSION_CAP = 3
_NUDGE_COOLDOWN_SECONDS = 300
_SIZE_NUDGE_MIN_TOKENS = 300_000
_DECISION_RE = None


def _has_decision_phrase(txt: str) -> bool:
    global _DECISION_RE
    if _DECISION_RE is None:
        import re
        _DECISION_RE = re.compile(
            r"\b(chose|decided|because|instead of|went with|going with|switched to|"
            r"prefer|better to|should use|will use|picking|opting for|let's use|"
            r"using .+ over|settled on|sticking with)\b",
            re.IGNORECASE,
        )
    return bool(_DECISION_RE.search(txt))


_CARRY_KEYS = (
    "_nudge_fill_pct_at_fire", "_nudge_fire_epoch", "_nudge_count",
    "_nudge_last_epoch", "_nudge_previous_score", "nudge_count",
    "last_nudge_time", "_fresh_nudge_fired", "_loop_warning_count",
    "progressive_bands_captured", "_last_fill_warn_level",
    "_last_tool_call_warn_level", "_warn_count", "_warn_last_epoch",
    "_warn_last_band", "_context_advisory_fired",
)

compute_quality_score = hook_quality_score.compute_quality_score
detect_context_window = hook_quality_score.detect_context_window
score_to_grade = hook_quality_score.score_to_grade


def _anchor_hash(fh, offset: int) -> str:
    if offset <= 0:
        return ""
    import hashlib
    start = max(0, offset - _ANCHOR_BYTES)
    fh.seek(start)
    return hashlib.sha256(fh.read(offset - start)).hexdigest()


def _iso_to_epoch(raw: Any) -> Optional[float]:
    if not raw or not isinstance(raw, str):
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def _extract_user_text(record: dict[str, Any]) -> str:
    msg = record.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                t = blk.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _extract_tool_result_text(block: dict[str, Any]) -> str:
    content = block.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(content) if content is not None else ""


def _empty_incremental_state() -> dict[str, Any]:
    return {
        "v": 2,
        "offset": 0,
        "device": 0,
        "inode": 0,
        "anchor": "",
        "idx": 0,
        "compactions": 0,
        "tool_calls": 0,
        "context_tokens": None,
        "model": None,
        "total_messages": 0,
        "user_turns": 0,
        "decisions_count": 0,
        "total_msg_chars": 0,
        "total_result_chars": 0,
        "total_reminder_chars": 0,
        "reads": [],
        "writes": [],
        "tool_results": [],
        "system_reminders": [],
        "messages": [],
        "agent_dispatches": [],
        "total_input": 0,
        "cache_read": 0,
        "started": None,
        "pending_agents": {},
        "completed_agents": [],
    }


_SNAPSHOT_TAIL_CAP = 256


def _compact_snapshot_for_disk(st: dict[str, Any]) -> dict[str, Any]:
    """Keep O(1) bounded rolling tails in persisted snapshot while preserving exact totals."""
    out = dict(st)
    for key in ("reads", "writes", "tool_results", "system_reminders", "messages", "agent_dispatches"):
        lst = st.get(key)
        if isinstance(lst, list) and len(lst) > _SNAPSHOT_TAIL_CAP:
            out[key] = lst[-_SNAPSHOT_TAIL_CAP:]
    return out


def _apply_record(st: dict[str, Any], rec: dict[str, Any], runtime: str) -> None:
    idx = st["idx"]
    ts = rec.get("timestamp", "")
    if ts and st["started"] is None:
        ep = _iso_to_epoch(ts)
        if ep is not None:
            st["started"] = int(ep)

    # Codex native JSONL handling
    rtype = rec.get("type")
    if runtime == "codex" or rtype in ("session_meta", "response_item", "event_msg", "turn_context"):
        if rtype == "turn_context":
            pl = rec.get("payload")
            if isinstance(pl, dict) and isinstance(pl.get("model"), str):
                st["model"] = pl["model"]
        elif rtype == "event_msg":
            pl = rec.get("payload")
            if isinstance(pl, dict):
                if pl.get("type") == "user_message":
                    txt = str(pl.get("message") or "")
                    st["messages"].append([idx, "user", len(txt), len(txt.split(None, 10)) > 10])
                    st["total_messages"] += 1
                    st["user_turns"] += 1
                    st["total_msg_chars"] += len(txt)
                elif pl.get("type") == "token_count":
                    info = pl.get("info")
                    if isinstance(info, dict):
                        last_u = info.get("last_token_usage") or info.get("total_token_usage")
                        if isinstance(last_u, dict):
                            inp = int(last_u.get("input_tokens") or 0)
                            cr = int(last_u.get("cached_input_tokens") or 0)
                            if inp > 0:
                                st["context_tokens"] = inp
                                st["total_input"] += inp
                                st["cache_read"] += max(0, cr)
        elif rtype == "response_item":
            pl = rec.get("payload")
            if isinstance(pl, dict):
                pt = pl.get("type")
                if pt == "message":
                    role = pl.get("role")
                    content = pl.get("content") or []
                    tlen = 0
                    sub = False
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                                txt = blk["text"]
                                tlen += len(txt)
                                if role == "user" and len(txt.split(None, 10)) > 10:
                                    sub = True
                                elif role == "assistant":
                                    if len(txt.split(None, 20)) > 20:
                                        sub = True
                                    if _has_decision_phrase(txt):
                                        st["decisions_count"] += 1
                    if role in ("user", "assistant"):
                        st["messages"].append([idx, role, tlen, sub])
                        st["total_messages"] += 1
                        st["total_msg_chars"] += tlen
                        if role == "user":
                            st["user_turns"] += 1
                elif pt in ("function_call", "custom_tool_call"):
                    st["tool_calls"] += 1
                    name = str(pl.get("name") or "")
                    if name == "apply_patch":
                        st["writes"].append([idx, "patch", ts])
                elif pt in ("function_call_output", "custom_tool_call_output"):
                    out = str(pl.get("output") or "")
                    st["tool_results"].append([idx, str(pl.get("call_id") or ""), len(out), False])
                    st["total_result_chars"] += len(out)
        st["idx"] = idx + 1
        return

    # Claude Code native JSONL handling (matches _measure/quality_archive.py:_parse_jsonl_for_quality)
    is_sidechain = bool(rec.get("isSidechain"))
    is_compact = rtype == "system" and (rec.get("subtype") == "compact_boundary" or "compactMetadata" in rec)
    if is_compact and not is_sidechain:
        st["compactions"] += 1
        st["total_messages"] = 0
        st["user_turns"] = 0
        st["decisions_count"] = 0
        st["total_msg_chars"] = 0
        st["total_result_chars"] = 0
        st["total_reminder_chars"] = 0
        st["reads"] = []
        st["writes"] = []
        st["tool_results"] = []
        st["system_reminders"] = []
        st["messages"] = []
        st["agent_dispatches"] = []
        md = rec.get("compactMetadata")
        post = md.get("postTokens") if isinstance(md, dict) else None
        st["context_tokens"] = post if isinstance(post, (int, float)) else None
        st["idx"] = idx + 1
        return

    if rtype == "system":
        msg_content = str(rec.get("message", ""))
        if "system-reminder" in msg_content:
            import hashlib
            ch = hashlib.sha256(msg_content.encode("utf-8", "replace")).hexdigest()[:16]
            st["system_reminders"].append([idx, ch, len(msg_content)])
            st["total_reminder_chars"] += len(msg_content)

    if rtype == "user":
        text = _extract_user_text(rec)
        is_sub = len(text.split(None, 10)) > 10
        st["messages"].append([idx, "user", len(text), is_sub])
        st["total_messages"] += 1
        st["user_turns"] += 1
        st["total_msg_chars"] += len(text)

    if rtype == "assistant":
        msg = rec.get("message")
        if not isinstance(msg, dict):
            msg = {}
        usage = msg.get("usage")
        if isinstance(usage, dict):
            inp = usage.get("input_tokens") or 0
            cr = usage.get("cache_read_input_tokens") or 0
            cc = usage.get("cache_creation_input_tokens") or 0
            tok = (
                (int(inp) if isinstance(inp, (int, float)) and inp > 0 else 0)
                + (int(cr) if isinstance(cr, (int, float)) and cr > 0 else 0)
                + (int(cc) if isinstance(cc, (int, float)) and cc > 0 else 0)
            )
            if tok > 0:
                st["context_tokens"] = tok
                st["total_input"] += tok
                if isinstance(cr, (int, float)) and cr > 0:
                    st["cache_read"] += int(cr)
        model_str = msg.get("model")
        if isinstance(model_str, str) and model_str:
            st["model"] = model_str

        content = msg.get("content")
        text_length = 0
        is_sub = False
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text":
                    txt = block.get("text", "")
                    if isinstance(txt, str):
                        text_length += len(txt)
                        if len(txt.split(None, 20)) > 20:
                            is_sub = True
                        if _has_decision_phrase(txt):
                            st["decisions_count"] += 1
                elif bt == "tool_use":
                    is_sub = True
                    st["tool_calls"] += 1
                    tname = block.get("name", "")
                    inp_d = block.get("input") if isinstance(block.get("input"), dict) else {}
                    if tname == "Read":
                        fp = inp_d.get("file_path", "")
                        if fp:
                            st["reads"].append([idx, fp, ts])
                    elif tname in ("Edit", "Write"):
                        fp = inp_d.get("file_path", "")
                        if fp:
                            st["writes"].append([idx, fp, ts])
                    elif tname in ("Task", "Agent"):
                        ptxt = inp_d.get("prompt", "")
                        st["agent_dispatches"].append([idx, len(str(ptxt)), 0])
                        tid = str(block.get("id") or "")
                        if tid:
                            st["pending_agents"][tid] = {
                                "model": inp_d.get("model", ""),
                                "description": str(inp_d.get("description") or ptxt or "")[:20],
                                "start_time": ts,
                                "status": "running",
                            }
        st["messages"].append([idx, "assistant", text_length, is_sub])
        st["total_messages"] += 1
        st["total_msg_chars"] += text_length

    if rtype == "tool_result" or (
        rtype == "user" and isinstance(rec.get("message"), dict)
        and isinstance(rec["message"].get("content"), list)
    ):
        msg = rec.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            completed_set = set(st["completed_agents"])
            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    rtxt = _extract_tool_result_text(block)
                    tid = str(block.get("tool_use_id") or "")
                    st["tool_results"].append([idx, tid, len(rtxt), False])
                    st["total_result_chars"] += len(rtxt)
                    if tid in st["pending_agents"] and tid not in completed_set:
                        st["completed_agents"].append(tid)
                        completed_set.add(tid)
                    if st["agent_dispatches"] and st["agent_dispatches"][-1][2] == 0:
                        st["agent_dispatches"][-1][2] = len(rtxt)

    st["idx"] = idx + 1


def parse_jsonl_incremental(
    filepath: Path,
    previous_snapshot: Optional[dict[str, Any]] = None,
    runtime: str = "claude",
) -> Optional[dict[str, Any]]:
    """Single-pass incremental canonical parser with anchored EOF snapshot + lossless line memo."""
    if not filepath or not filepath.is_file():
        return None
    st = _empty_incremental_state()
    try:
        with open(filepath, "rb") as fh:
            fst = os.fstat(fh.fileno())
            size = fst.st_size
            resumed = False
            if isinstance(previous_snapshot, dict) and previous_snapshot.get("v") == 2:
                try:
                    poff = int(previous_snapshot.get("offset", -1))
                    if (
                        0 <= poff <= size
                        and int(previous_snapshot.get("device", -1)) == fst.st_dev
                        and int(previous_snapshot.get("inode", -1)) == fst.st_ino
                        and _anchor_hash(fh, poff) == str(previous_snapshot.get("anchor", ""))
                    ):
                        st = {
                            **previous_snapshot,
                            "reads": list(previous_snapshot.get("reads") or []),
                            "writes": list(previous_snapshot.get("writes") or []),
                            "tool_results": [list(x) for x in (previous_snapshot.get("tool_results") or [])],
                            "system_reminders": list(previous_snapshot.get("system_reminders") or []),
                            "messages": list(previous_snapshot.get("messages") or []),
                            "agent_dispatches": [list(x) for x in (previous_snapshot.get("agent_dispatches") or [])],
                            "pending_agents": dict(previous_snapshot.get("pending_agents") or {}),
                            "completed_agents": list(previous_snapshot.get("completed_agents") or []),
                        }
                        resumed = True
                except (ValueError, TypeError, OSError):
                    resumed = False

            offset = int(st["offset"]) if resumed else 0
            if offset < size:
                fh.seek(offset)
                unread = size - offset
                # Fast bulk read for files <= 16 MB (avoids 13,000 Python readline+tell syscalls).
                if unread <= 16 * 1024 * 1024:
                    raw_bytes = fh.read(unread)
                    raw_lines = raw_bytes.splitlines(True)
                    if raw_lines and not raw_lines[-1].endswith(b"\n"):
                        raw_lines.pop()
                    consumed = sum(len(ln) for ln in raw_lines)
                    offset += consumed
                else:
                    raw_lines = []
                    while True:
                        line_start = fh.tell()
                        raw = fh.readline(_MAX_LINE_BYTES + 1)
                        if not raw:
                            break
                        if len(raw) > _MAX_LINE_BYTES:
                            while raw and not raw.endswith(b"\n"):
                                raw = fh.readline(65536)
                            if not raw.endswith(b"\n"):
                                fh.seek(line_start)
                                break
                            offset = fh.tell()
                            continue
                        if not raw.endswith(b"\n"):
                            fh.seek(line_start)
                            break
                        offset = fh.tell()
                        raw_lines.append(raw)

                # Bounded lossless raw-line decode memo + fast path for repeated lines.
                decode_memo: dict[bytes, Optional[dict[str, Any]]] = {}
                summary_memo: dict[bytes, Optional[tuple]] = {}
                for raw in raw_lines:
                    if len(raw) <= 65536 and raw in summary_memo:
                        sm = summary_memo[raw]
                        if sm is not None:
                            _apply_fast_summary(st, sm)
                        continue
                    if len(raw) <= 65536 and raw in decode_memo:
                        rec = decode_memo[raw]
                    else:
                        stripped = raw.strip()
                        if not stripped:
                            rec = None
                        else:
                            try:
                                parsed = json.loads(stripped)
                                rec = parsed if isinstance(parsed, dict) else None
                            except ValueError:
                                rec = None
                        if len(raw) <= 65536:
                            if len(decode_memo) >= 32:
                                decode_memo.clear()
                                summary_memo.clear()
                            decode_memo[raw] = rec
                    if rec is not None:
                        sm = _try_compile_summary(rec, runtime) if len(raw) <= 65536 else None
                        if sm is not None:
                            summary_memo[raw] = sm
                            _apply_fast_summary(st, sm)
                        else:
                            _apply_record(st, rec, runtime)
                    elif len(raw) <= 65536:
                        summary_memo[raw] = None

            st["offset"] = offset
            st["device"] = fst.st_dev
            st["inode"] = fst.st_ino
            st["anchor"] = _anchor_hash(fh, offset)
    except OSError:
        return None
    return st


def _try_compile_summary(rec: dict[str, Any], runtime: str) -> Optional[tuple]:
    """Precompute an immutable per-line delta for non-compaction/non-agent records."""
    rtype = rec.get("type")
    if rtype == "system" or runtime == "codex" or rtype in ("session_meta", "response_item", "event_msg", "turn_context"):
        return None
    if rtype not in ("user", "assistant", "tool_result"):
        return None
    # Compute delta against a tiny scratch state; bail if agents/compactions touched.
    tmp = _empty_incremental_state()
    _apply_record(tmp, rec, runtime)
    if tmp["compactions"] or tmp["pending_agents"] or tmp["completed_agents"] or tmp["agent_dispatches"] or tmp["system_reminders"]:
        return None
    return (
        tmp["started"],
        tmp["tool_calls"],
        tmp["context_tokens"],
        tmp["model"],
        tmp["total_messages"],
        tmp["user_turns"],
        tmp["decisions_count"],
        tmp["total_msg_chars"],
        tmp["total_result_chars"],
        tmp["total_input"],
        tmp["cache_read"],
        tuple((m[1], m[2], m[3]) for m in tmp["messages"]),
        tuple((r[1], r[2]) for r in tmp["reads"]),
        tuple((w[1], w[2]) for w in tmp["writes"]),
        tuple((tr[1], tr[2]) for tr in tmp["tool_results"]),
    )


def _apply_fast_summary(st: dict[str, Any], sm: tuple) -> None:
    idx = st["idx"]
    (started, tc, ctx_tok, model, tm, ut, dc, tmc, trc, ti, cr, msgs, reads, writes, tres) = sm
    if started is not None and st["started"] is None:
        st["started"] = started
    if tc:
        st["tool_calls"] += tc
    if ctx_tok is not None:
        st["context_tokens"] = ctx_tok
    if model is not None:
        st["model"] = model
    if tm:
        st["total_messages"] += tm
    if ut:
        st["user_turns"] += ut
    if dc:
        st["decisions_count"] += dc
    if tmc:
        st["total_msg_chars"] += tmc
    if trc:
        st["total_result_chars"] += trc
    if ti:
        st["total_input"] += ti
    if cr:
        st["cache_read"] += cr
    for role, tlen, is_sub in msgs:
        st["messages"].append([idx, role, tlen, is_sub])
    for fp, ts in reads:
        st["reads"].append([idx, fp, ts])
    for fp, ts in writes:
        st["writes"].append([idx, fp, ts])
    for tid, rlen in tres:
        st["tool_results"].append([idx, tid, rlen, False])
    st["idx"] = idx + 1


def _recent_compact_boundary(path: Path, within_s: float = _COMPACT_BOUNDARY_FRESH_S) -> bool:
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - _COMPACT_TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return False
    i = tail.rfind(_COMPACT_MARK)
    while i >= 0:
        start = tail.rfind(b"\n", 0, i) + 1
        end = tail.find(b"\n", i)
        try:
            row = json.loads(tail[start:end if end >= 0 else len(tail)])
        except Exception:
            row = None
        if isinstance(row, dict) and row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            ts = _iso_to_epoch(row.get("timestamp"))
            return ts is not None and 0 <= time.time() - ts <= within_s
        i = tail.rfind(_COMPACT_MARK, 0, start)
    return False


def _settled_compactions(parsed: int, prev_result: dict[str, Any], post_compact: bool) -> int:
    try:
        prev = max(0, int(prev_result.get("compactions", 0) or 0))
        last = float(prev_result.get("_compact_bumped_at") or 0)
    except (TypeError, ValueError):
        prev, last = 0, 0.0
    if prev > parsed and 0 <= time.time() - last < _COMPACT_BUMP_WINDOW_S:
        return prev
    return parsed + 1 if post_compact else parsed


def _maybe_quality_warn(result: dict[str, Any], warn_threshold: int) -> bool:
    score = result.get("score")
    if score is None or score >= warn_threshold:
        return False
    warn_count = int(result.get("_warn_count", 0) or 0)
    last_epoch = float(result.get("_warn_last_epoch", 0) or 0)
    last_band = result.get("_warn_last_band")
    band = int(score // 10)
    if warn_count >= _NUDGE_SESSION_CAP:
        return False
    now = time.time()
    if now - last_epoch < _NUDGE_COOLDOWN_SECONDS:
        return False
    if last_band is not None and band >= last_band:
        return False
    result["_warn_count"] = warn_count + 1
    result["_warn_last_epoch"] = now
    result["_warn_last_band"] = band
    return True


def quality_cache_path(ctx: hook_context.HookContext, session_id: str, transcript_path: str = "") -> Path:
    stem = ""
    if transcript_path and os.path.isfile(transcript_path):
        stem = os.path.splitext(os.path.basename(transcript_path))[0]
    sid = hook_context.sanitize_session_id(stem or session_id)
    if sid == "unknown" and session_id:
        sid = hook_context.sanitize_session_id(session_id)
    return ctx.QUALITY_CACHE_DIR / f"quality-cache-{sid}.json"


def update_quality_cache(
    session_id: str,
    transcript_path: str = "",
    *,
    force: bool = False,
    post_compact: bool = False,
    warn: bool = False,
    warn_threshold: int = 70,
    quiet: bool = True,
    throttle_seconds: int = 120,
    runtime: str = "",
    ctx: Optional[hook_context.HookContext] = None,
    warn_sink: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Single canonical quality-cache update (no measure.py import)."""
    c = ctx or hook_context.build_context(runtime or None)
    filepath = Path(transcript_path) if (transcript_path and os.path.isfile(transcript_path)) else None
    cache_path = quality_cache_path(c, session_id, transcript_path)

    if filepath is None:
        prev = hook_context.read_json_dict(cache_path)
        return prev if prev else {"measured": False, "score": None, "last_measured_score": None}

    if not force and cache_path.is_file():
        try:
            cstat = cache_path.stat()
            fstat = filepath.stat()
            if (time.time() - cstat.st_mtime) < throttle_seconds and fstat.st_mtime <= cstat.st_mtime:
                prev = hook_context.read_json_dict(cache_path)
                return prev if prev else {"measured": False, "score": None, "last_measured_score": None}
        except OSError:
            pass

    prev_result = hook_context.read_json_dict(cache_path) if cache_path.is_file() else {}
    prev_snap = prev_result.get("_r7_snapshot") if isinstance(prev_result.get("_r7_snapshot"), dict) else None
    st = parse_jsonl_incremental(filepath, prev_snap, runtime=c.runtime)

    if st is None:
        return prev_result if prev_result else {"measured": False, "score": None, "last_measured_score": None}

    parsed_compactions = int(st.get("compactions", 0))
    need_bump = post_compact and not _recent_compact_boundary(filepath)
    settled = _settled_compactions(parsed_compactions, prev_result, need_bump)
    unmeasured = len(st.get("messages") or []) == 0 and st.get("context_tokens") is None
    last_measured = prev_result.get("last_measured_score", prev_result.get("score", 100.0))

    result = compute_quality_score(
        c, st, session_id=session_id, compactions_override=settled,
        unmeasured=unmeasured, last_measured_score=last_measured,
    )
    result["last_measured_score"] = result["score"] if result["measured"] else last_measured
    for k in _CARRY_KEYS:
        if k in prev_result and k not in result:
            result[k] = prev_result[k]
    result["total_messages"] = int(st.get("total_messages") or len(st.get("messages") or []))
    result["decisions_found"] = int(st.get("decisions_count") or 0)
    result["turns"] = int(st.get("user_turns") or sum(1 for m in (st.get("messages") or []) if m[1] == "user"))
    prev_comp = int(prev_result.get("compactions", 0) or 0)
    if post_compact and settled > max(parsed_compactions, prev_comp):
        result["_compact_bumped_at"] = time.time()
    elif prev_result.get("_compact_bumped_at"):
        result["_compact_bumped_at"] = prev_result["_compact_bumped_at"]

    now = time.time()
    result["ts"] = now
    result["updated_at"] = now
    result["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now))
    result["session_file"] = filepath.name
    result["model"] = st.get("model")
    result["session_start_ts"] = st.get("started")
    completed = set(st.get("completed_agents") or ())
    result["active_agents"] = [
        v for k, v in (st.get("pending_agents") or {}).items() if k not in completed
    ][-5:]
    ti = int(st.get("total_input") or 0)
    result["cache_hit_rate"] = round(int(st.get("cache_read") or 0) / float(ti), 3) if ti else 0
    result["_r7_snapshot"] = _compact_snapshot_for_disk(st)

    if warn and result["measured"] and _maybe_quality_warn(result, warn_threshold):
        ctx_toks = st.get("context_tokens") or 0
        size_ok = isinstance(ctx_toks, (int, float)) and ctx_toks >= _SIZE_NUDGE_MIN_TOKENS
        if result["score"] < 50:
            msg = (
                f"[Token Optimizer] Quality {result['score']}/100 (critical). /clear with checkpoint."
                if size_ok else f"[Token Optimizer] Quality {result['score']}/100 (critical)."
            )
        else:
            msg = (
                f"[Token Optimizer] Quality {result['score']}/100. /compact."
                if size_ok else f"[Token Optimizer] Quality {result['score']}/100."
            )
        if warn_sink is not None:
            warn_sink.append(msg)
        else:
            print(msg)

    hook_context.atomic_write_json(cache_path, result, durable=False)
    return result
