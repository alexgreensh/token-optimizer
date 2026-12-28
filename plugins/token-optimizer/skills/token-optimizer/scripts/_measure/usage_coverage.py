"""Explicit usage-coverage state machine and fail-closed evidence verification.

States for an item's usage over a window (default 30 days):
  - UNKNOWN:       Missing DB/transcripts, incomplete/corrupt parse, unreadable
                   file, capped/timed-out scan, or unsupported runtime.
  - OBSERVING:     Valid observations exist, but observed history spans fewer
                   than `window_days` full days, or the item changed/moved
                   within the window.
  - AMBIGUOUS:     Identity collision, unmatched ToolSearch, or unattributed
                   use that could plausibly match this item.
  - USED:          At least one direct, indirect, delegated, or slash use
                   observed in the window.
  - COMPLETE_ZERO: Complete uninterrupted observation spanning >= `window_days`
                   full days, stable item identity older than `window_days`,
                   and zero positive or ambiguous evidence.

Allowed transitions:
  UNKNOWN       -> OBSERVING | USED | AMBIGUOUS
  OBSERVING     -> OBSERVING | USED | AMBIGUOUS | COMPLETE_ZERO | UNKNOWN
  AMBIGUOUS     -> USED | AMBIGUOUS | UNKNOWN
  COMPLETE_ZERO -> USED | AMBIGUOUS | UNKNOWN
  USED          -> USED | UNKNOWN

Governing invariant:
  ONLY `COMPLETE_ZERO` may claim "0 uses in N days" or enter an archive/disable
  proposal. Every other non-USED state MUST fail closed (never preselected,
  never labeled "0 uses in 30 days").
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Set, Tuple

from . import usage_evidence

STATE_UNKNOWN = "unknown"
STATE_OBSERVING = "observing"
STATE_AMBIGUOUS = "ambiguous"
STATE_USED = "used"
STATE_COMPLETE_ZERO = "complete_zero"

VALID_STATES = frozenset({
    STATE_UNKNOWN,
    STATE_OBSERVING,
    STATE_AMBIGUOUS,
    STATE_USED,
    STATE_COMPLETE_ZERO,
})

ALLOWED_TRANSITIONS = {
    STATE_UNKNOWN: frozenset({STATE_UNKNOWN, STATE_OBSERVING, STATE_USED, STATE_AMBIGUOUS}),
    STATE_OBSERVING: frozenset({STATE_OBSERVING, STATE_USED, STATE_AMBIGUOUS, STATE_COMPLETE_ZERO, STATE_UNKNOWN}),
    STATE_AMBIGUOUS: frozenset({STATE_USED, STATE_AMBIGUOUS, STATE_UNKNOWN}),
    STATE_COMPLETE_ZERO: frozenset({STATE_COMPLETE_ZERO, STATE_USED, STATE_AMBIGUOUS, STATE_UNKNOWN}),
    STATE_USED: frozenset({STATE_USED, STATE_UNKNOWN}),
}

COVERAGE_META_KEY = "usage_coverage_state"


def _parse_iso_day(value: Any) -> Optional[str]:
    if not isinstance(value, str) or len(value) < 10:
        return None
    day = value[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
        return day
    except ValueError:
        return None


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def record_collect_coverage(
    conn: sqlite3.Connection,
    *,
    complete: bool,
    truncated: bool = False,
    unreadable_count: int = 0,
    incomplete_count: int = 0,
    reason: str = "",
) -> None:
    """Persist collector coverage state in token_optimizer_meta."""
    payload = {
        "complete": bool(complete and not truncated and unreadable_count == 0 and incomplete_count == 0),
        "truncated": bool(truncated),
        "unreadable_count": int(unreadable_count),
        "incomplete_count": int(incomplete_count),
        "reason": str(reason or ("complete" if complete else "partial")),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS token_optimizer_meta (key TEXT PRIMARY KEY, value TEXT)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO token_optimizer_meta (key, value) VALUES (?, ?)",
            (COVERAGE_META_KEY, json.dumps(payload, sort_keys=True, separators=(",", ":"))),
        )
    except sqlite3.Error:
        pass


def read_collect_coverage(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Read persisted collector coverage state; absent meta means no cap recorded."""
    try:
        row = conn.execute(
            "SELECT value FROM token_optimizer_meta WHERE key = ?",
            (COVERAGE_META_KEY,),
        ).fetchone()
        if row and row[0]:
            data = json.loads(row[0])
            if isinstance(data, dict):
                return data
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return {"complete": True, "truncated": False, "unreadable_count": 0, "incomplete_count": 0, "reason": "unrecorded"}


def db_observed_history(conn: sqlite3.Connection, days: int = 30, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Inspect session_log to determine real observed days and DB completeness."""
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    cutoff_day = (now_dt - timedelta(days=days)).date().isoformat()
    today_day = now_dt.date().isoformat()

    observed_days: Set[str] = set()
    all_days: Set[str] = set()
    incomplete = False
    reasons = []

    meta = read_collect_coverage(conn)
    if not meta.get("complete", True):
        incomplete = True
        reasons.append(str(meta.get("reason") or "collector_partial"))

    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(session_log)")}
    except sqlite3.Error:
        return {
            "complete": False,
            "state": STATE_UNKNOWN,
            "observed_days": [],
            "earliest_day": None,
            "span_days": 0,
            "reasons": ["no_session_log"],
        }

    usage_col = "parent_daily_usage_json" if "parent_daily_usage_json" in cols else (
        "daily_usage_json" if "daily_usage_json" in cols else None
    )
    metrics_col = "daily_metrics_json" if "daily_metrics_json" in cols else None
    inc_col = "incomplete" if "incomplete" in cols else None
    first_col = "first_activity_day" if "first_activity_day" in cols else None
    date_col = "date" if "date" in cols else None

    select_parts = [
        usage_col or "NULL",
        metrics_col or "NULL",
        inc_col or "0",
        first_col or "NULL",
        date_col or "NULL",
    ]
    try:
        rows = conn.execute("SELECT " + ", ".join(select_parts) + " FROM session_log").fetchall()
    except sqlite3.Error:
        return {
            "complete": False,
            "state": STATE_UNKNOWN,
            "observed_days": [],
            "earliest_day": None,
            "span_days": 0,
            "reasons": ["query_error"],
        }

    for raw_usage, raw_metrics, row_inc, first_day, row_date in rows:
        if row_inc:
            incomplete = True
            reasons.append("incomplete_db_row")
        for candidate in (first_day, row_date):
            d = _parse_iso_day(candidate)
            if d:
                all_days.add(d)
                if cutoff_day <= d <= today_day:
                    observed_days.add(d)
        if raw_usage:
            try:
                parsed = json.loads(raw_usage)
                if not isinstance(parsed, dict):
                    incomplete = True
                    reasons.append("malformed_daily_usage")
                else:
                    for day in parsed:
                        d = _parse_iso_day(day)
                        if d:
                            all_days.add(d)
                            if cutoff_day <= d <= today_day:
                                observed_days.add(d)
            except (ValueError, TypeError):
                incomplete = True
                reasons.append("corrupt_daily_usage")
        if raw_metrics:
            try:
                parsed = json.loads(raw_metrics)
                if not isinstance(parsed, dict):
                    incomplete = True
                    reasons.append("malformed_daily_metrics")
                else:
                    for day in parsed:
                        d = _parse_iso_day(day)
                        if d:
                            all_days.add(d)
                            if cutoff_day <= d <= today_day:
                                observed_days.add(d)
            except (ValueError, TypeError):
                incomplete = True
                reasons.append("corrupt_daily_metrics")

    earliest_day = min(all_days) if all_days else None
    span_days = 0
    if earliest_day:
        try:
            earliest_dt = datetime.strptime(earliest_day, "%Y-%m-%d").date()
            span_days = max(0, (now_dt.date() - earliest_dt).days)
        except ValueError:
            span_days = 0

    has_full_window = bool(earliest_day and earliest_day <= cutoff_day and not incomplete)
    if incomplete:
        state = STATE_UNKNOWN
    elif not all_days:
        state = STATE_UNKNOWN
        reasons.append("no_observed_history")
    elif not has_full_window:
        state = STATE_OBSERVING
        reasons.append(f"observed_span_{span_days}d_lt_{days}d")
    else:
        state = STATE_COMPLETE_ZERO

    return {
        "complete": has_full_window,
        "incomplete": incomplete,
        "state": state,
        "observed_days": sorted(observed_days),
        "all_days": sorted(all_days),
        "earliest_day": earliest_day,
        "span_days": span_days,
        "window_days": days,
        "reasons": sorted(set(reasons)),
    }


def scan_live_usage(facade: Any, cutoff: str, days: int = 30) -> Optional[Dict[str, Any]]:
    """Scan live transcripts (including copies and subagents) fail-closed.

    Returns None when transcripts are absent, unreadable, or ANY parse is None
    or marked `incomplete=True`.
    """
    used: Set[str] = set()
    tools: Set[str] = set()
    mcp_servers: Set[str] = set()
    observed_days: Set[str] = set()
    earliest_ts: Optional[datetime] = None
    seen_paths: Set[str] = set()

    files = facade._find_all_jsonl_files(days=days)
    if not files:
        return None

    # Check if discovery itself flagged unreadable or truncated files.
    if getattr(facade, "_last_jsonl_scan_incomplete", False):
        return None

    sub_finder = getattr(facade, "_session_subagent_files", None) or getattr(facade, "_find_subagent_jsonl_files", None)
    copy_finder = getattr(facade, "_session_copy_files", None)

    for entry in files:
        path = entry[0]
        related = [path]
        if callable(copy_finder):
            try:
                related.extend(copy_finder(path))
            except Exception:
                return None
        if callable(sub_finder):
            try:
                related.extend(sub_finder(path))
            except Exception:
                return None

        for transcript in related:
            key = str(transcript)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            parsed = facade._parse_session_jsonl(transcript)
            if not isinstance(parsed, dict) or parsed.get("incomplete"):
                return None
            if not isinstance(parsed.get("daily_metrics"), dict):
                return None

            fts = _parse_iso_dt(parsed.get("first_ts"))
            if fts is not None and (earliest_ts is None or fts < earliest_ts):
                earliest_ts = fts

            for field, target in (("skills_used", used), ("tool_calls", tools)):
                lifetime = parsed.get(field)
                if lifetime is None:
                    lifetime = {}
                if not isinstance(lifetime, dict):
                    return None
                target.update(name for name, count in lifetime.items() if count)

            for srv in parsed.get("mcp_servers_used") or ():
                if isinstance(srv, str) and srv:
                    mcp_servers.add(srv)

            for day, metrics in parsed["daily_metrics"].items():
                d = _parse_iso_day(day)
                if d:
                    observed_days.add(d)
                if day < cutoff:
                    continue
                if (not isinstance(metrics, dict)
                        or not isinstance(metrics.get("skills"), dict)
                        or not isinstance(metrics.get("tool_calls"), dict)):
                    return None
                used.update(name for name, count in metrics["skills"].items() if count)
                tools.update(name for name, count in metrics["tool_calls"].items() if count)

    for t in tools:
        srv = usage_evidence.mcp_server_from_tool(t)
        if srv:
            mcp_servers.add(srv)

    return {
        "used": used,
        "tools": tools,
        "mcp_servers": mcp_servers,
        "observed_days": sorted(observed_days),
        "earliest_day": min(observed_days) if observed_days else None,
        "earliest_ts": earliest_ts.isoformat() if earliest_ts else None,
        "complete": True,
    }


def assess_window_coverage(
    db_cov: Dict[str, Any],
    live_info: Optional[Dict[str, Any]],
    *,
    days: int = 30,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Combine DB and live coverage into one authoritative state."""
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    cutoff_day = (now_dt - timedelta(days=days)).date().isoformat()
    cutoff_ts = now_dt - timedelta(days=days)

    reasons = list(db_cov.get("reasons") or ())
    if live_info is None or not live_info.get("complete"):
        reasons.append("live_usage_incomplete")
        return {
            "complete": False,
            "state": STATE_UNKNOWN,
            "observed_days": sorted(db_cov.get("observed_days") or ()),
            "earliest_day": db_cov.get("earliest_day"),
            "span_days": int(db_cov.get("span_days") or 0),
            "reasons": sorted(set(reasons)),
        }

    if db_cov.get("incomplete"):
        return {
            "complete": False,
            "state": STATE_UNKNOWN,
            "observed_days": sorted(set(db_cov.get("observed_days") or ()) | set(live_info.get("observed_days") or ())),
            "earliest_day": db_cov.get("earliest_day") or live_info.get("earliest_day"),
            "span_days": int(db_cov.get("span_days") or 0),
            "reasons": sorted(set(reasons)),
        }

    all_days = set(db_cov.get("all_days") or ()) | set(live_info.get("observed_days") or ())
    earliest_day = min(all_days) if all_days else None
    span_days = 0
    if earliest_day:
        try:
            span_days = max(0, (now_dt.date() - datetime.strptime(earliest_day, "%Y-%m-%d").date()).days)
        except ValueError:
            span_days = 0

    # Require real observed activity spanning at least `days` full days.
    # Also check exact timestamp when live earliest_ts is available without older DB days.
    earliest_ts = _parse_iso_dt(live_info.get("earliest_ts"))
    meets_day_span = bool(earliest_day and earliest_day <= cutoff_day and span_days >= days)
    if meets_day_span and earliest_ts is not None and not (db_cov.get("earliest_day") and db_cov["earliest_day"] < earliest_day):
        # If the earliest known activity timestamp is strictly younger than 30*24h
        # (and DB has no strictly earlier day), still observing.
        if earliest_ts > cutoff_ts + timedelta(hours=24):
            meets_day_span = False

    if not all_days:
        return {
            "complete": False,
            "state": STATE_UNKNOWN,
            "observed_days": [],
            "earliest_day": None,
            "span_days": 0,
            "reasons": sorted(set(reasons + ["no_observed_history"])),
        }

    if not meets_day_span:
        return {
            "complete": False,
            "state": STATE_OBSERVING,
            "observed_days": sorted(all_days),
            "earliest_day": earliest_day,
            "span_days": span_days,
            "reasons": sorted(set(reasons + [f"observed_span_{span_days}d_lt_{days}d"])),
        }

    return {
        "complete": True,
        "state": STATE_COMPLETE_ZERO,
        "observed_days": sorted(all_days),
        "earliest_day": earliest_day,
        "span_days": span_days,
        "reasons": [],
    }


def evidence_fingerprint(facade: Any) -> Optional[str]:
    """Fast stat-only fingerprint of local evidence for cache invalidation (next_actions)."""
    if not any(hasattr(facade, attr) for attr in ("CLAUDE_DIR", "TRENDS_DB", "SETTINGS_PATH")):
        return None
    parts = []
    try:
        parts.append("inv:" + usage_evidence.inventory_generation(facade))
    except Exception:
        parts.append("inv:err")

    for label, path in (
        ("db", getattr(facade, "TRENDS_DB", None)),
        ("settings", getattr(facade, "SETTINGS_PATH", None)),
    ):
        if path is None:
            continue
        try:
            st = os.stat(path)
            parts.append(f"{label}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{label}:missing")

    # Latest transcript mtime/count in CLAUDE_DIR/projects (fast scandir only).
    claude_dir = getattr(facade, "CLAUDE_DIR", None)
    if claude_dir is not None:
        proj_root = Path(claude_dir) / "projects"
        latest_ns = 0
        count = 0
        try:
            if proj_root.is_dir():
                for proj in os.scandir(proj_root):
                    if not proj.is_dir():
                        continue
                    try:
                        for ent in os.scandir(proj.path):
                            if ent.name.endswith(".jsonl"):
                                count += 1
                                try:
                                    st = ent.stat()
                                    if st.st_mtime_ns > latest_ns:
                                        latest_ns = st.st_mtime_ns
                                except OSError:
                                    pass
                    except OSError:
                        continue
        except OSError:
            pass
        parts.append(f"tr:{count}:{latest_ns}")

    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]
