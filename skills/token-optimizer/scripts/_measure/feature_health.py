"""Feature health: tell any user when a savings feature has gone quiet.

For each savings feature this compares how often it fired in the last 30 days
with how often it fired before, scaled by how active the user was in each
period (distinct active days). A feature that used to fire on a share of the
user's active days and now fires far less than that share predicts is flagged.

Universal by design: no fixed dates, no absolute event thresholds. The only
constants are statistical: a warning needs an expected count of at least
MIN_EXPECTED events (under a Poisson model, seeing zero by chance when about
six are expected is under a 0.3% event), so light users are never warned on
noise and heavy users are warned early.

Read-only. An unavailable database or missing table never reads as zero: the
result says ``available: False`` (or ``status: "unknown"`` per feature).
Pure stdlib; never imported by measure.py itself, only by the dashboard.
"""
from __future__ import annotations

import sqlite3
from bisect import bisect_left
from datetime import datetime, timedelta
from pathlib import Path

RECENT_DAYS = 30
HISTORY_DAYS = 180          # earlier rate looks back at most this far
MIN_EXPECTED = 6.0          # expected events needed before "quiet" can fire
QUIET_RATIO = 0.15          # observed/expected at or below this = went quiet
FADING_RATIO = 0.4          # below this (with enough volume) = fading
MIN_EXPECTED_FADING = 12.0
ZERO_EFFECT_MIN = 8         # recent events needed to judge "fires, saves nothing"
ZERO_EFFECT_SHARE = 0.9

# (key, label, table, column, names, prefix_match)
# delta_read and structure_map also write a mirror row to compression_events;
# only the savings_events row is counted so nothing is double counted.
FEATURES = (
    ("structure_map", "Structure map", "savings_events", "event_type", ("structure_map",), False),
    ("delta_read", "Delta re-reads", "savings_events", "event_type", ("delta_read",), False),
    ("big_read_preview", "Big non-code read previews", "savings_events", "event_type", ("big_read_preview",), False),
    ("crossturn_dedup", "Cross-turn dedup", "compression_events", "feature", ("crossturn_dedup",), False),
    ("hint_followed", "Followed hints", "savings_events", "event_type", ("hint_followed",), False),
    ("first_read_skeleton", "First-read skeleton", "compression_events", "feature", ("first_read_skeleton",), False),
    ("tool_archive", "Tool output archive", "savings_events", "event_type", ("tool_archive",), False),
    ("builtin_grep", "Built-in Grep compression", "savings_events", "event_type", ("builtin_grep",), False),
    ("builtin_glob", "Built-in Glob compression", "savings_events", "event_type", ("builtin_glob",), False),
    # Per-command bash categories were folded into one pipeline over time;
    # grouping them keeps that rename from reading as an outage.
    ("bash_compression", "Bash compression", "compression_events", "feature", ("bash_compress_", "bash_generic"), True),
    ("build_output_compress", "Build output compression", "compression_events", "feature", ("build_output_compress",), False),
    ("pipe_compress", "Bash pipelines", "compression_events", "feature", ("pipe_compress",), False),
    ("bash_reread_unchanged", "Bash unchanged file re-reads", "compression_events", "feature", ("bash_reread_unchanged",), False),
    ("large_output_policy", "Large Bash output policy", "compression_events", "feature", ("large_output_policy",), False),
    ("carry_file_read_shrink", "Bash unchanged file-read carry shrink", "compression_events", "feature", ("carry_file_read_shrink",), False),
    ("carry_search_shrink", "Bash search carry shrink", "compression_events", "feature", ("carry_search_shrink",), False),
    ("carry_dup_block_shrink", "Bash duplicate-block carry shrink", "compression_events", "feature", ("carry_dup_block_shrink",), False),
    ("carry_log_noise_shrink", "Bash log-noise carry shrink", "compression_events", "feature", ("carry_log_noise_shrink",), False),
    ("carry_shell_noise_shrink", "Repeated shell startup errors", "compression_events", "feature", ("carry_shell_noise_shrink",), False),
    ("checkpoint_restore", "Checkpoint restore", "savings_events", "event_type", ("checkpoint_restore",), False),
    ("resume_lean", "Lean resume", "savings_events", "event_type", ("resume_lean",), False),
)

# Known false positives, excluded from the user's own "earlier rate" so a history
# padded with them cannot make a healthy feature read as "went quiet".
# feature key -> (twin feature in the same table, seconds). An event counts as a
# false positive when the twin feature logged the SAME command within that many
# seconds: two installs saw one call, one compressed it and the other claimed it
# was a repeat (the duplicate-install pattern).
FALSE_POSITIVE_TWINS = {"crossturn_dedup": ("bash_compress_pipeline", 3.0)}

_SAVED_EXPR = {
    "savings_events": "COALESCE(tokens_saved, 0)",
    "compression_events": "COALESCE(original_tokens, 0) - COALESCE(compressed_tokens, 0)",
}


def _connect_ro(db_path):
    if db_path is None:
        return None
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.5)
        conn.execute("SELECT 1").fetchone()
        return conn
    except sqlite3.Error:
        return None


def _tables(conn):
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return set()


def _where(column, names, prefix):
    if prefix:
        parts, params = [], []
        for n in names:
            if n.endswith("_"):
                parts.append(f"{column} LIKE ? ESCAPE '!'")
                params.append(n.replace("_", "!_") + "%")
            else:
                parts.append(f"{column} = ?")
                params.append(n)
        return "(" + " OR ".join(parts) + ")", params
    marks = ",".join("?" for _ in names)
    return f"{column} IN ({marks})", list(names)


def _epoch(ts):
    try:
        return (datetime.fromisoformat(str(ts)[:26]).replace(tzinfo=None) - datetime(1970, 1, 1)).total_seconds()
    except (ValueError, TypeError):
        return None


def _without_twins(conn, table, column, names, twin, since, recent_start):
    """Recount a feature with twin-confirmed false positives removed.

    Returns (recent, zero_recent, earlier, first_earlier, last), or None when the
    table cannot tell commands apart (then the plain counts stand).
    """
    twin_name, seconds = twin
    try:
        if "command_pattern" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            return None
        where, params = _where(column, names, False)
        events = conn.execute(
            f"SELECT timestamp, {_SAVED_EXPR[table]}, command_pattern FROM {table} "
            f"WHERE {where} AND timestamp >= ?", params + [since]).fetchall()
        twins = {}
        for ts, cmd in conn.execute(
                f"SELECT timestamp, command_pattern FROM {table} "
                f"WHERE {column} = ? AND command_pattern IS NOT NULL AND timestamp >= ?", (twin_name, since)):
            t = _epoch(ts)
            if t is not None:
                twins.setdefault(cmd, []).append(t)
    except sqlite3.Error:
        return None
    for times in twins.values():
        times.sort()
    recent = zero_recent = earlier = 0
    first_earlier = last = None
    for ts, saved, cmd in events:
        t = _epoch(ts)
        times = twins.get(cmd) if (cmd and t is not None) else None
        if times:
            i = bisect_left(times, t - seconds)
            if i < len(times) and times[i] <= t + seconds:
                continue
        last = ts if last is None or ts > last else last
        if ts >= recent_start:
            recent += 1
            zero_recent += 1 if saved <= 0 else 0
        else:
            earlier += 1
            first_earlier = ts if first_earlier is None or ts < first_earlier else first_earlier
    return recent, zero_recent, earlier, first_earlier, last


def _active_days(conn, tables, start, end):
    """Distinct days with any recorded activity in [start, end)."""
    days = set()
    queries = []
    if "session_log" in tables:
        queries.append("SELECT DISTINCT substr(date, 1, 10) FROM session_log WHERE date >= ? AND date < ?")
    for t in ("savings_events", "compression_events"):
        if t in tables:
            queries.append(f"SELECT DISTINCT substr(timestamp, 1, 10) FROM {t} WHERE timestamp >= ? AND timestamp < ?")
    for q in queries:
        try:
            days.update(r[0] for r in conn.execute(q, (start, end)) if r[0])
        except sqlite3.Error:
            continue
    return days


def _status(recent, expected, earlier, zero_recent, zero_effect_events=None):
    zero_effect_events = recent if zero_effect_events is None else zero_effect_events
    if zero_effect_events >= ZERO_EFFECT_MIN and zero_recent >= ZERO_EFFECT_SHARE * zero_effect_events:
        return "no_effect"
    if expected is None:
        return "new" if recent else ("never" if not earlier else "idle")
    if expected >= MIN_EXPECTED and recent <= QUIET_RATIO * expected:
        return "quiet"
    if expected >= MIN_EXPECTED_FADING and recent < FADING_RATIO * expected:
        return "fading"
    if recent == 0:
        return "rare"
    return "ok"


_MESSAGES = {
    "quiet": "Used to fire on your sessions and has gone quiet. It may be broken or switched off.",
    "fading": "Firing far less than your own earlier rate.",
    "no_effect": "Fires, but recorded no saving. The hook may report a replacement that never took effect.",
}


def collect(db_path, now=None, recent_days=RECENT_DAYS):
    """Return the feature-health payload. Never writes; never raises."""
    try:
        return _collect(db_path, now, recent_days)
    except Exception:  # fail-open: the dashboard must always render
        return {"available": False, "features": [], "warnings": 0}


def _collect(db_path, now, recent_days):
    now = now or datetime.now()
    if getattr(now, "tzinfo", None) is not None:
        now = now.replace(tzinfo=None)
    conn = _connect_ro(db_path)
    if conn is None:
        return {"available": False, "features": [], "warnings": 0}
    try:
        tables = _tables(conn)
        if not tables & {"savings_events", "compression_events"}:
            return {"available": False, "features": [], "warnings": 0}
        recent_start = (now - timedelta(days=recent_days)).isoformat()
        history_start = (now - timedelta(days=recent_days + HISTORY_DAYS)).isoformat()
        end = (now + timedelta(days=1)).isoformat()
        recent_active = len(_active_days(conn, tables, recent_start, end))
        rows = []
        for key, label, table, column, names, prefix in FEATURES:
            row = {"feature": key, "label": label, "events": None, "earlier_events": None,
                   "expected": None, "last_event": None, "status": "unknown", "warning": False}
            if table not in tables:
                rows.append(row)
                continue
            where, params = _where(column, names, prefix)
            try:
                recent, zero_recent, credited_recent = conn.execute(
                    f"SELECT COUNT(*), COALESCE(SUM({_SAVED_EXPR[table]} <= 0), 0), "
                    f"COALESCE(SUM({_SAVED_EXPR[table]} > 0), 0) FROM {table} "
                    f"WHERE {where} AND timestamp >= ?", params + [recent_start]).fetchone()
                earlier, first_earlier = conn.execute(
                    f"SELECT COUNT(*), MIN(timestamp) FROM {table} WHERE {where} "
                    f"AND timestamp >= ? AND timestamp < ?", params + [history_start, recent_start]).fetchone()
                last = conn.execute(f"SELECT MAX(timestamp) FROM {table} WHERE {where}", params).fetchone()[0]
            except sqlite3.Error:
                rows.append(row)
                continue
            if key in FALSE_POSITIVE_TWINS:
                kept = _without_twins(conn, table, column, names, FALSE_POSITIVE_TWINS[key], history_start, recent_start)
                if kept is not None:
                    recent, zero_recent, earlier, first_earlier, last = kept
            expected = None
            if earlier and first_earlier:
                # Earlier rate = events per active day since the feature first fired
                # in the lookback, so a feature added mid-history is not diluted.
                earlier_active = len(_active_days(conn, tables, str(first_earlier)[:10], recent_start))
                if earlier_active:
                    expected = round(earlier / earlier_active * recent_active, 1)
            zero_effect_events = recent
            zero_effect_zeroes = zero_recent
            if key == "checkpoint_restore":
                # Zero-credit restores audit a successful serve. Only rows that
                # claimed credit belong in the zero-effect rate at all.
                zero_effect_events = credited_recent
                zero_effect_zeroes = 0
            status = _status(recent, expected, earlier, zero_effect_zeroes, zero_effect_events)
            row.update(events=recent, earlier_events=earlier, expected=expected,
                       last_event=str(last)[:10] if last else None, status=status,
                       warning=status in ("quiet", "no_effect"))
            if status in _MESSAGES:
                row["message"] = _MESSAGES[status]
            rows.append(row)
        return {"available": True, "window_days": recent_days, "active_days": recent_active,
                "features": rows, "warnings": sum(1 for r in rows if r["warning"])}
    except sqlite3.Error:
        return {"available": False, "features": [], "warnings": 0}
    finally:
        conn.close()
