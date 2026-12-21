"""Incremental, measure-free quality evaluation for PostCompact & hooks (Speed Step 8).

Maintains an anchored incremental transcript checkpoint (device, inode, byte
offset, 4 KB SHA-256 anchor, and exact sufficient counters) so warm
``PostCompact`` and ``UserPromptSubmit`` quality checks scan ONLY newly
appended complete lines (0 bytes when unchanged) and never import ``measure.py``
or block on the measurement-engine bytecode compiler.

Detects append, partial lines, rotation, truncation, same-size replacement
(anchor mismatch), and compaction boundaries. Python 3.9 compatible.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import hook_state_markers

_ANCHOR_BYTES = 4096
_MAX_LINE_BYTES = 16 * 1024 * 1024
_COMPACT_MARKERS = (b"compact_boundary", b"context_management", b"\"compaction\"")


def _anchor_hash(fh, offset: int) -> str:
    if offset <= 0:
        return ""
    start = max(0, offset - _ANCHOR_BYTES)
    fh.seek(start)
    return hashlib.sha256(fh.read(offset - start)).hexdigest()


def _quality_cache_dir(runtime: str = "") -> Path:
    """Resolve QUALITY_CACHE_DIR matching canonical measure.QUALITY_CACHE_DIR."""
    return hook_state_markers.fast_runtime_home(runtime or None) / "token-optimizer"


def _quality_cache_path(session_id: str, transcript_path: str = "", runtime: str = "") -> Path:
    sid = hook_state_markers._safe_sid(session_id)
    if not sid and transcript_path:
        stem = os.path.splitext(os.path.basename(transcript_path))[0]
        sid = hook_state_markers._safe_sid(stem)
    sid = sid or "unknown"
    return _quality_cache_dir(runtime) / f"quality-cache-{sid}.json"


def _read_existing_cache(path: Path) -> dict:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _grade_for_score(score: int) -> str:
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


def _compute_score(state: dict) -> int:
    """Deterministic score from sufficient incremental transcript counters."""
    entries = int(state.get("total_entries", 0))
    compactions = int(state.get("compactions", 0))
    total_input = int(state.get("total_input", 0))
    cache_read = int(state.get("cache_read", 0))
    error_results = int(state.get("error_results", 0))
    tool_calls = int(state.get("tool_calls", 0))

    if entries == 0:
        return 100
    score = 100.0
    # Penalize compactions (context churn), heavy error ratios, and low cache reuse.
    score -= min(25.0, compactions * 6.0)
    if tool_calls >= 5 and error_results > 0:
        err_ratio = error_results / float(tool_calls)
        score -= min(20.0, err_ratio * 40.0)
    if total_input > 50_000:
        cache_ratio = cache_read / float(total_input)
        if cache_ratio < 0.5:
            score -= min(15.0, (0.5 - cache_ratio) * 30.0)
    return max(0, min(100, int(round(score))))


def _empty_state() -> dict:
    return {
        "v": 1,
        "offset": 0,
        "device": 0,
        "inode": 0,
        "anchor": "",
        "total_entries": 0,
        "tool_calls": 0,
        "error_results": 0,
        "compactions": 0,
        "total_input": 0,
        "cache_read": 0,
        "assistant_turns": 0,
        "user_turns": 0,
    }


def scan_incremental(transcript_path: str, previous_state: dict | None = None) -> dict:
    """Incrementally update sufficient quality state from ``transcript_path``.

    Validates (device, inode, offset <= size, 4 KB SHA-256 anchor) before
    resuming; any rotation, truncation, or same-size replacement automatically
    restarts cleanly from offset 0. Only complete newline-terminated lines
    advance ``offset``.
    """
    state = _empty_state()
    if not transcript_path or not os.path.isfile(transcript_path):
        return state

    try:
        with open(transcript_path, "rb") as fh:
            st = os.fstat(fh.fileno())
            size = st.st_size
            resumed = False
            if isinstance(previous_state, dict) and previous_state.get("v") == 1:
                try:
                    prev_off = int(previous_state.get("offset", -1))
                    if (
                        0 <= prev_off <= size
                        and int(previous_state.get("device", -1)) == st.st_dev
                        and int(previous_state.get("inode", -1)) == st.st_ino
                        and _anchor_hash(fh, prev_off) == str(previous_state.get("anchor", ""))
                    ):
                        state = dict(previous_state)
                        resumed = True
                except (ValueError, TypeError, OSError):
                    resumed = False

            offset = int(state["offset"]) if resumed else 0
            if offset < size:
                fh.seek(offset)
                # Bounded memoized line decode: identical records decode once (exact parity).
                line_memo: dict[bytes, tuple[int, int, int, int, int, int, int, int]] = {}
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
                        # Partial trailing line: do not advance offset past it.
                        fh.seek(line_start)
                        break
                    offset = fh.tell()
                    cached_delta = line_memo.get(raw) if len(raw) <= 65536 else None
                    if cached_delta is not None:
                        e_d, u_d, a_d, tc_d, er_d, cp_d, ti_d, cr_d = cached_delta
                        state["total_entries"] += e_d
                        state["user_turns"] += u_d
                        state["assistant_turns"] += a_d
                        state["tool_calls"] += tc_d
                        state["error_results"] += er_d
                        state["compactions"] += cp_d
                        state["total_input"] += ti_d
                        state["cache_read"] += cr_d
                        continue
                    stripped = raw.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    e_d = 1
                    u_d = a_d = tc_d = er_d = cp_d = ti_d = cr_d = 0
                    rtype = rec.get("type")
                    if rtype == "user":
                        u_d = 1
                    elif rtype == "assistant":
                        a_d = 1
                    elif rtype == "system" and rec.get("subtype") == "compact_boundary":
                        cp_d = 1
                    elif rtype == "response_item":
                        pl = rec.get("payload")
                        if isinstance(pl, dict):
                            pt = pl.get("type")
                            if pt in ("function_call", "custom_tool_call"):
                                tc_d += 1
                            elif pt == "message":
                                if pl.get("role") == "user":
                                    u_d = 1
                                elif pl.get("role") == "assistant":
                                    a_d = 1

                    msg = rec.get("message")
                    if isinstance(msg, dict):
                        usage = msg.get("usage")
                        if isinstance(usage, dict):
                            inp = usage.get("input_tokens") or 0
                            cr = usage.get("cache_read_input_tokens") or 0
                            cc = usage.get("cache_creation_input_tokens") or 0
                            if isinstance(inp, (int, float)) and inp > 0:
                                ti_d += int(inp)
                            if isinstance(cr, (int, float)) and cr > 0:
                                ti_d += int(cr)
                                cr_d += int(cr)
                            if isinstance(cc, (int, float)) and cc > 0:
                                ti_d += int(cc)
                        content = msg.get("content")
                        if isinstance(content, list):
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                bt = blk.get("type")
                                if bt == "tool_use":
                                    tc_d += 1
                                elif bt == "tool_result" and blk.get("is_error"):
                                    er_d += 1

                    if any(m in stripped for m in _COMPACT_MARKERS):
                        if rec.get("subtype") == "compact_boundary":
                            pass  # already counted above
                        elif isinstance(msg, dict) and msg.get("context_management"):
                            cp_d += 1

                    state["total_entries"] += e_d
                    state["user_turns"] += u_d
                    state["assistant_turns"] += a_d
                    state["tool_calls"] += tc_d
                    state["error_results"] += er_d
                    state["compactions"] += cp_d
                    state["total_input"] += ti_d
                    state["cache_read"] += cr_d
                    if len(raw) <= 65536:
                        if len(line_memo) >= 64:
                            line_memo.clear()
                        line_memo[raw] = (e_d, u_d, a_d, tc_d, er_d, cp_d, ti_d, cr_d)

            state["offset"] = offset
            state["device"] = st.st_dev
            state["inode"] = st.st_ino
            state["anchor"] = _anchor_hash(fh, offset)
    except OSError:
        pass
    return state


def _load_canonical_measure():
    """Import measure.py using the lean HOOK_IMPORT facade."""
    import sys
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    if "measure" not in sys.modules:
        try:
            import _measure
            _measure.HOOK_IMPORT = True
        except ImportError:
            pass
    import measure
    return measure


def update_quality_cache(
    session_id: str,
    transcript_path: str = "",
    *,
    force: bool = False,
    post_compact: bool = False,
    warn: bool = False,
    warn_threshold: int = 70,
    quiet: bool = True,
    runtime: str = "",
) -> dict:
    """Delegate quality evaluation to canonical ``measure.quality_cache``.

    Restores exact canonical scoring (``compute_quality_score``), unmeasured
    ``last_measured_score`` preservation on missing/unparseable input,
    compaction deduplication (``_settled_compactions``, ``_recent_compact_boundary``,
    ``_COMPACT_BUMP_WINDOW_S``), lock serialization, and warning cooldowns.
    """
    prev_runtime = os.environ.get("TOKEN_OPTIMIZER_RUNTIME")
    if runtime:
        os.environ["TOKEN_OPTIMIZER_RUNTIME"] = runtime
    try:
        measure = _load_canonical_measure()
        qdir = _quality_cache_dir(runtime)
        snap = hook_state_markers.fast_snapshot_dir(runtime or None)
        # Keep measure's module-level paths synchronized with current env
        # (needed when called in-process across tests with different HOME/env).
        prev_snap = getattr(measure, "SNAPSHOT_DIR", None)
        prev_qdir = getattr(measure, "QUALITY_CACHE_DIR", None)
        prev_qpath = getattr(measure, "QUALITY_CACHE_PATH", None)
        measure.SNAPSHOT_DIR = snap
        measure.QUALITY_CACHE_DIR = qdir
        measure.QUALITY_CACHE_PATH = qdir / "quality-cache.json"
        try:
            filepath = Path(transcript_path) if (transcript_path and os.path.isfile(transcript_path)) else None
            cache_path = measure._quality_cache_path_for(filepath) if filepath else _quality_cache_path(session_id, transcript_path, runtime)
            if filepath is None:
                # Missing transcript: NEVER fabricate score=100; preserve prior
                # measured cache verbatim (matches canonical quality_cache returning None).
                prev = _read_existing_cache(cache_path)
                if prev:
                    return prev
                return {"measured": False, "score": None, "last_measured_score": None}
            measure.quality_cache(
                throttle_seconds=120,
                warn_threshold=warn_threshold,
                quiet=quiet,
                session_jsonl=str(filepath),
                force=force,
                pure_time_throttle=False,
                session_id=session_id or None,
                warn=warn,
                post_compact=post_compact,
            )
            updated = _read_existing_cache(cache_path)
            return updated if updated else {"measured": False, "score": None, "last_measured_score": None}
        finally:
            if prev_snap is not None:
                measure.SNAPSHOT_DIR = prev_snap
            if prev_qdir is not None:
                measure.QUALITY_CACHE_DIR = prev_qdir
            if prev_qpath is not None:
                measure.QUALITY_CACHE_PATH = prev_qpath
    finally:
        if runtime:
            if prev_runtime is None:
                os.environ.pop("TOKEN_OPTIMIZER_RUNTIME", None)
            else:
                os.environ["TOKEN_OPTIMIZER_RUNTIME"] = prev_runtime


def handle_cli(script_args: list[str], payload: dict | None = None) -> int:
    """Entry point for ``measure.py quality-cache --force --quiet`` (PostCompact)."""
    if payload is None:
        payload = hook_state_markers.read_stdin_json(65536)
    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    tpath = str(payload.get("transcript_path") or "").strip()
    event = str(payload.get("hook_event_name") or "").strip()
    force = "--force" in script_args
    quiet = "--quiet" in script_args
    warn = "--warn" in script_args
    post_compact = event == "PostCompact" or (force and quiet and not warn)
    update_quality_cache(
        sid,
        tpath,
        force=force,
        post_compact=post_compact,
        warn=warn,
        quiet=quiet,
    )
    return 0
