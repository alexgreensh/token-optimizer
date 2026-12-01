"""Like-for-like price evidence for the work-normalized transformation.

The transformation compares cost per unit of work in a baseline window with
the same figure now, both priced on one CURRENT reference card per model
family. Generation movement inside a family (Opus 4.x -> Opus 5.x) is vendor
or model drift and cannot count as a Token Optimizer saving or loss; movement
between families still counts because routing work is real behavior change.
This module preserves the detailed per-model class evidence needed to reprice
a frozen baseline as current reference cards change.

A baseline pinned before per-class token sums were kept cannot be re-priced
until those sums are rebuilt from its transcripts; until then the older fixed
card stays in use and is named as such on the page.
"""

import json
import os
import sqlite3

from . import like_for_like, run_memo

CLASSES = ("input", "output", "cache_read", "cache_write")
_ZERO = {"sessions": 0, "usd": 0.0, "tokens": 0.0, "flat_usd": 0.0, "api_calls": 0, "messages": 0,
         "unmessaged_tokens": 0.0}
# A rebuilt baseline may differ this much from the pinned one and still lend it
# its class split; beyond that the transcripts are no longer the same window.
_REBUILD_TOLERANCE = 0.02
# How a baseline counts messages. 3: billed days only, undated multiday sessions
# missing. Rows frozen (or resumed) under an older basis keep it, so they are
# re-counted from the ledger while it still holds their window.
MESSAGES_BASIS = 3


def price_rows(facade, rows, tier, api_calls_unknown=None):
    """Sum parent rows: engine-priced USD, fixed-card USD, class tokens, work units."""
    if not rows:
        return None
    default_model = facade._default_model_for_runtime()
    fr = facade._WEIGHT_POOL_FLAT_RATES
    usd = flat_usd = tokens = 0.0
    api_calls = messages = 0
    classes = dict.fromkeys(CLASSES, 0.0)
    unmessaged = 0.0
    billed = 0
    for r in rows:
        fi, cw, cr, out = facade._session_token_vector(r[:5])
        if fi + cw + cr + out <= 0:
            # No usage on this day. Usually a resume, fork or teleport copy whose
            # requests another transcript already counted, but it can also be a real
            # prompt with no billed reply, a failed billing parse or a zero-token
            # model. Its dollars are absent, so its messages and calls stay out of the
            # ratio too; METHODOLOGY states the error in each direction.
            continue
        billed += 1
        if not int(r[8] or 0):
            unmessaged += fi + cw + cr + out
        tokens += fi + cw + cr + out
        for key, value in zip(CLASSES, (fi, out, cr, cw)):
            classes[key] += value
        flat_usd += (fi * fr["input"] + out * fr["output"]
                     + cr * fr["cache_read"] + cw * fr["cache_write"]) / 1_000_000
        api_calls += int(r[7] or 0)
        messages += int(r[8] or 0)
        usage = facade._safe_json_dict(r[5]) or facade._safe_json_dict(r[6]) or {}
        grand = sum(int(v or 0) for v in usage.values() if v)
        if len(r) > 9 and facade._safe_json_dict(r[9]):
            cost = facade._cost_from_model_breakdown(facade._safe_json_dict(r[9]), tier=tier)
        elif grand > 0:
            # Share denominator is the session TOTAL, so an unpriced (non-Claude, local)
            # model is proxy-priced at the runtime default rather than letting a small
            # priced sliver stand for the whole session. Same rule as _cost_per_session.
            cost = 0.0
            for model, toks in usage.items():
                share = int(toks or 0) / grand
                if share <= 0:
                    continue
                cost += share * facade._get_model_cost(
                    model if facade._is_priced_model(model, tier) else default_model,
                    int(fi), int(out), int(cr), int(cw), tier=tier)
        else:
            cost = facade._get_model_cost(default_model, int(fi), int(out), int(cr), int(cw), tier=tier)
        usd += cost
    return {"sessions": billed, "usd": usd, "tokens": tokens,
            "flat_usd": flat_usd, "api_calls": api_calls, "messages": messages,
            "classes": classes, "unmessaged_tokens": unmessaged,
            "model_classes": like_for_like.rows_to_model_classes(facade, rows),
            # Sessions whose dated per-day call evidence was never recorded.
            # api_calls is then a lower bound, not a measured total.
            "api_calls_unknown": int(api_calls_unknown or 0)}


def messages_sql(baseline=False):
    """Per-row message count. Current side: missing (0) where the stored count
    predates the current message rule (see session_activity.MESSAGES_VERSION).
    Baseline side: the stored count, which can only understate a saving."""
    from session_activity import BASELINE_MESSAGES_SQL, MESSAGES_SQL
    return BASELINE_MESSAGES_SQL if baseline else MESSAGES_SQL


def own_rows_sql(facade):
    """SQL that leaves out Claude transcripts an older version booked to another runtime.

    Its finder only ever stored <claude home>/projects/<project>/<session>.jsonl; other
    runtimes key their own rows differently. Claude Code and Codex keep every row."""
    if getattr(facade, "detect_runtime", lambda: "claude")() in ("claude", "codex"):
        return ""
    return "AND REPLACE(COALESCE(jsonl_path, ''), '\\', '/') NOT LIKE '%/projects/%/%.jsonl' "


_DAILY = {"model_daily": ("date,model,total_tokens", None),
          "skill_daily": ("date,skill,session_count,invocations", "skills_json"),
          "subagent_daily": ("date,agent_type,spawn_count", "subagents_json")}


def own_table(facade, conn, table):
    """`table` without those rows, as a relation to read from. The daily tables keep
    no path, so where such rows exist their totals are added up again from the rest.
    Nothing stored changes: a ledger shared with Claude Code keeps Claude's days."""
    own = own_rows_sql(facade)
    if not own:
        return table
    if table not in _DAILY:
        return "(SELECT * FROM %s WHERE 1 %s)" % (table, own)
    return run_memo.conn_memo("own_table", conn, (table, own), lambda: _own_daily(facade, conn, table, own))


def _own_daily(facade, conn, table, own):
    if not conn.execute("SELECT 1 FROM session_log WHERE NOT (1 %s) LIMIT 1" % own).fetchone():
        return table
    facade.ensure_activity_view(conn)
    columns, source = _DAILY[table]
    sums = {}
    for day, every, parent in conn.execute(
            "SELECT date,%s,%s FROM session_activity WHERE 1 %s" % (
                source or "all_model_usage_json", source or "model_usage_json", own)).fetchall():
        for name, amount in (facade._safe_json_dict(every) or facade._safe_json_dict(parent)).items():
            name = name if source else facade._normalize_model_name(name)
            if name is not None:
                found = sums.setdefault((day, name), [0, 0])
                found[0] += 1
                found[1] += int(amount or 0)
    rows = [[day, name] + (found if table == "skill_daily" else found[1:])
            for (day, name), found in sums.items()]
    return "(SELECT %s FROM json_each('%s'))" % (
        ",".join("json_extract(value,'$[%d]') AS %s" % pair for pair in enumerate(columns.split(","))),
        json.dumps(rows).replace("'", "''"))


def classes_of(metrics):
    """The arm's class token sums, or None when it was priced before they were kept."""
    try:
        classes = metrics.get("classes")
        if not isinstance(classes, dict):
            return None
        out = {k: float(classes[k]) for k in CLASSES}
        return out if all(v == v and v >= 0 for v in out.values()) and sum(out.values()) > 0 else None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def lend_messages(frozen, conn, window, parser_version):
    """Pinned anchors counted whole sessions, not their in-window days. While the
    ledger still holds the same window (tokens agree), use its message count, the
    rule the current arm uses. In memory, no rescan; an aged-out window keeps its
    larger count, which can only understate the saving."""
    from session_activity import ledger_window_units
    try:
        messages, tokens, unmessaged = ledger_window_units(conn, window[0], window[1], parser_version)
        old = float(frozen["tokens"])
        if frozen.get("messages_basis") == MESSAGES_BASIS or messages <= 0 or old <= 0 or abs(tokens - old) > _REBUILD_TOLERANCE * old:
            return False
        if "sessions" in frozen and messages_complete(frozen) and not messages_complete(
                dict(frozen, messages=messages, unmessaged_tokens=unmessaged)):
            return False  # never trade a complete baseline for a dark one
        frozen["messages"] = messages
        frozen["unmessaged_tokens"] = unmessaged
        return True
    except (KeyError, TypeError, ValueError):
        return False


def other_units(unit, before, now, before_usd, now_usd):
    """The same two arms per every unit the headline does not use, for disclosure
    only: [{"unit", "capacity_pct"}]. Capacity is the cost-per-unit ratio minus one."""
    out = []
    candidates = [("message", before.get("messages"), now.get("messages"),
                   messages_complete(before) and messages_complete(now)),
                  ("api_call", before.get("api_calls"), now.get("api_calls"),
                   not (before.get("api_calls_unknown") or now.get("api_calls_unknown"))),
                  ("output_token", (classes_of(before) or {}).get("output"),
                   (classes_of(now) or {}).get("output"), True)]
    for name, b, n, usable in candidates:
        counted = b and n and b > 0 and n > 0 and before_usd > 0 and now_usd > 0
        if name == unit or not (usable and counted or name == "api_call"):
            continue
        if not counted:
            # A data gap never hides the API-call row: the reader is told it is missing.
            out.append({"unit": name, "capacity_pct": None, "missing": True})
            continue
        out.append({"unit": name,
                    "capacity_pct": round(((before_usd / b) / (now_usd / n) - 1) * 100, 1),
                    **({} if usable else {"partial": True})})
    return out


def messages_complete(arm):
    """Message counts can carry the headline: every session has at least one, and
    at most 5% of the arm's tokens sit on days with none recorded."""
    tokens = float(arm.get("tokens") or 0)
    return (arm["messages"] > 0 and arm["messages"] >= arm["sessions"]
            and float(arm.get("unmessaged_tokens") or 0) <= 0.05 * tokens)


def lend_classes(frozen, fresh):
    """Give a frozen month its class split from the same month re-read from the
    ledger, when the two still agree. True when `frozen` was changed."""
    try:
        has_classes = bool(classes_of(frozen))
        has_models = bool((frozen or {}).get("model_classes"))
        if (has_classes and has_models) or not fresh:
            return False
        split = classes_of(fresh)
        old, new = float(frozen["flat_usd"]), float(fresh["flat_usd"])
        if not split or not (old > 0 and new > 0) or abs(new - old) > _REBUILD_TOLERANCE * old:
            return False
        changed = False
        if split and not has_classes:
            frozen["classes"] = {k: split[k] * old / new for k in CLASSES}
            changed = True
        if fresh.get("model_classes") and not has_models:
            frozen["model_classes"] = like_for_like.scale_model_classes(fresh["model_classes"], old / new)
            changed = True
        return changed
    except (KeyError, TypeError, ValueError):
        return False


def card(facade, days):
    """{class: $/MTok} the user paid this period, or None with no priced usage.

    Each class rate is the token-weighted average of the exact cards of the
    models that ran. Cache writes blend the 5-minute and 1-hour rates as used.
    A class with no tokens takes the average card of the models that ran.
    """
    try:
        usage = facade._routing_usage_by_model(days=days) or {}
        spent = dict.fromkeys(CLASSES, 0.0)
        used = dict.fromkeys(CLASSES, 0.0)
        weights = []
        for model, parts in usage.items():
            rates = facade._routing_class_rates(model)
            if not rates:
                continue  # unpriced or free: its price is not known, so it sets none
            split = {"input": [("fresh_input", "fresh_input")], "output": [("output", "output")],
                     "cache_read": [("cache_read", "cache_read")],
                     "cache_write": [("cache_create_5m", "cache_create_5m"), ("cache_create_1h", "cache_create_1h")]}
            total = 0.0
            for name, pairs in split.items():
                for bucket, rate in pairs:
                    tokens = float(parts.get(bucket) or 0)
                    if tokens > 0:
                        spent[name] += tokens * rates[rate]
                        used[name] += tokens
                        total += tokens
            if total > 0:
                weights.append((total, {"input": rates["fresh_input"], "output": rates["output"],
                                        "cache_read": rates["cache_read"], "cache_write": rates["cache_create_5m"]}))
        whole = sum(w for w, _ in weights)
        if whole <= 0:
            return None
        out = {}
        for name in CLASSES:
            rate = spent[name] / used[name] if used[name] > 0 else sum(w * r[name] for w, r in weights) / whole
            if not (rate == rate and rate > 0):
                return None
            out[name] = round(rate, 6)
        return out
    except Exception:
        return None


def apply(facade, before, now, days):
    """Both arms on the user's own card: {"basis", "rates", "before_usd", "now_usd"}.

    None when either arm lacks class sums or no priced usage exists; the caller
    then keeps the fixed card.
    """
    b, n = classes_of(before or {}), classes_of(now or {})
    if not b or not n:
        return None
    rates = card(facade, days)
    if not rates:
        return None

    def value(classes):
        return sum(classes[k] * rates[k] for k in CLASSES) / 1_000_000

    before_usd, now_usd = value(b), value(n)
    if not (before_usd > 0 and now_usd > 0):
        return None
    return {"basis": "own_prices", "rates": rates, "before_usd": before_usd, "now_usd": now_usd}


def _blank():
    return dict(_ZERO, classes=dict.fromkeys(CLASSES, 0.0), model_classes={})


def _walk(facade, progress, start, end, budget_seconds, tier):
    """Price a few more transcripts into `progress`. True when every file is done."""
    files = sorted(str(f) for f, _mtime, _proj in facade._find_all_jsonl_files(None))
    seen = set(progress.get("seen") or [])
    metrics = progress["metrics"]
    metrics.setdefault("classes", dict.fromkeys(CLASSES, 0.0))
    metrics.setdefault("model_classes", {})
    deadline = facade.time.monotonic() + budget_seconds
    cursor = int(progress.get("cursor") or 0)
    while cursor < len(files) and facade.time.monotonic() < deadline:
        fp = files[cursor]
        cursor += 1
        uuid = facade._canonical_session_uuid(fp) or fp
        if uuid in seen:
            continue  # another copy of a session already priced
        seen.add(uuid)
        row = facade._pretool_session_row(fp, start, end, progress.setdefault("requests", {}))
        priced = facade._price_parent_rows([row], tier) if row else None
        if priced:
            for key in _ZERO:
                metrics[key] = (metrics.get(key) or 0) + (priced.get(key) or 0)
            for key in CLASSES:
                metrics["classes"][key] += priced["classes"][key]
            like_for_like.merge_model_classes(metrics["model_classes"], priced.get("model_classes"))
    progress["cursor"], progress["seen"] = cursor, sorted(seen)
    return cursor >= len(files)


def _usable(facade, metrics):
    return (metrics["sessions"] >= facade._SESSION_WEIGHT_MIN_ANCHOR_SESSIONS
            and metrics["api_calls"] > 0 and metrics["flat_usd"] > 0)


def _fill_classes(facade, state, budget_seconds, tier):
    """Rebuild the class split of an already pinned baseline, without unpinning it.

    The pinned figures stay as they are. The rebuilt split is adopted only when
    the transcripts still reproduce the pinned total; otherwise the baseline
    keeps the fixed card for good.
    """
    window = state.get("window")
    if not (isinstance(window, list) and len(window) == 2):
        state["classes_status"] = "unavailable"
        return
    fill = state.get("class_fill")
    if (isinstance(fill, dict) and isinstance(fill.get("metrics"), dict)
            and "model_classes" not in fill["metrics"]):
        # A fill started before per-model evidence existed cannot be resumed:
        # its already-seen transcripts would be missing from the new arm.
        fill = None
    if not isinstance(fill, dict) or not isinstance(fill.get("metrics"), dict):
        fill = {"cursor": 0, "seen": [], "metrics": _blank()}
    if not _walk(facade, fill, window[0], window[1], budget_seconds, tier):
        state["class_fill"] = fill
        return
    state.pop("class_fill", None)
    old, new = float(state["metrics"]["flat_usd"]), float(fill["metrics"]["flat_usd"])
    if old > 0 and new > 0 and abs(new - old) <= _REBUILD_TOLERANCE * old:
        scale = old / new
        state["metrics"]["classes"] = {k: fill["metrics"]["classes"][k] * scale for k in CLASSES}
        state["metrics"]["model_classes"] = like_for_like.scale_model_classes(fill["metrics"].get("model_classes"), scale)
        state["classes_filled_at"] = facade.datetime.now().isoformat()
    else:
        state["classes_status"] = "unavailable"


def anchor_step(facade, budget_seconds=None, tier=None):
    """Build the pinned pre-install anchor a few transcripts at a time.

    The ledger keeps a rolling window, so the months before install age out of
    it; their transcripts usually remain on disk. Each call prices up to
    `budget_seconds` of them with the same ruler as the live pool and banks
    running sums, then pins the result once the window is done. A window with
    too few surviving transcripts is marked unavailable, so the check stops.
    An anchor pinned before class sums were kept gets them rebuilt the same way.
    Returns the state string. Never raises.
    """
    path = facade.SNAPSHOT_DIR / facade._PRETOOL_ANCHOR_FILE
    try:
        if getattr(facade, "detect_runtime", lambda: "claude")() not in ("claude", "codex"):
            return "unavailable"  # no transcripts of its own here: an empty walk would pin a half-built anchor
        state = facade.json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(state, dict) or state.get("activity_basis") != 1:
            # State written before activity dating (or surviving an archive
            # collision) was computed on session-date windows; rebuild it.
            state = {}
        if state and not owner_ok(facade, state):
            # Another runtime's anchor, or one whose source the ledger cannot vouch for.
            state = {}
        window = facade._pretool_window()
        if window and state.get("window") != list(window):
            state = {}
        if (state.get("status") == "building" and isinstance(state.get("metrics"), dict)
                and "model_classes" not in state["metrics"]):
            # Same migration rule for an anchor build interrupted by the upgrade.
            state = {}
        if state.get("status") == "unavailable":
            return "unavailable"
        if tier is None:
            tier = facade._load_pricing_tier()
        if state.get("status") == "pinned":
            metrics = state.get("metrics") or {}
            if (classes_of(metrics) and metrics.get("model_classes")) or state.get("classes_status") == "unavailable":
                return "pinned"
            _fill_classes(facade, state, budget_seconds, tier)
            facade._write_baseline_state(path, state)
            return "pinned"
        window = facade._pretool_window()
        if not window:
            return "no_baseline"
        start, end = window
        if state.get("window") != [start, end] or state.get("rates") != facade._WEIGHT_POOL_FLAT_RATES:
            state = {"status": "building", "window": [start, end], "rates": facade._WEIGHT_POOL_FLAT_RATES,
                     "activity_basis": 1, "cursor": 0, "seen": [], "metrics": dict(_blank(), messages_basis=MESSAGES_BASIS)}
        if _walk(facade, state, start, end, budget_seconds, tier):
            m = state["metrics"]
            state = {"status": "pinned" if _usable(facade, m) else "unavailable", "window": [start, end],
                     "rates": facade._WEIGHT_POOL_FLAT_RATES, "activity_basis": 1, "metrics": m,
                     "label": f"your earliest tracked month ({start} to {end})",
                     "pinned_at": facade.datetime.now().isoformat()}
        state["runtime"] = getattr(facade, "detect_runtime", lambda: "claude")()
        if not park_foreign(facade, path):
            return "error"
        facade._write_baseline_state(path, state)
        return state["status"]
    except Exception:
        return "error"


def owner_ok(facade, state):
    """True when a stored baseline may be shown by the running runtime."""
    return owner(facade, state) is not False


OWNER_NOTE = "This baseline is from an older version, owner not recorded."


def owner(facade, state):
    """Whose a stored baseline is: True this runtime's, False another's, "unrecorded".

    A stamp must match exactly. Versions before 5.13.86 wrote none and the rows age
    out, so an unstamped one is refused only when the rows prove it another runtime's
    (see _rows_say). Otherwise it is shown, with OWNER_NOTE unless the rows reproduce
    it or it lies in Claude Code's or Codex's own home with nothing against it."""
    if not isinstance(state, dict):
        return False
    stamp = state.get("runtime")
    if stamp is not None:
        return stamp == getattr(facade, "detect_runtime", lambda: "claude")()
    adopted, home = state.get("adopted_from"), getattr(facade, "RUNTIME_DIR", None)
    here = not own_rows_sql(facade) and (not adopted or bool(home) and home in type(home)(adopted).parents)
    if here and "metrics" in state:
        return True  # rows can only confirm a month anchor, never refuse it
    said = run_memo.db_memo("owner", getattr(facade, "TRENDS_DB", ""), json.dumps(state, sort_keys=True, default=str),
                            lambda: _rows_say(facade, state))
    if said is None:
        return here or "unrecorded"
    return "unrecorded" if said == "differs" else said


def window_rows(rows):
    """One (input, output, write 5m, write 1h, hit rate) per session from
    (date, id, the same five) rows, as the frozen baseline averages them."""
    vectors = {}
    for row in rows:
        acc = vectors.setdefault(row[1], [0.0] * 5)
        for i in range(4):
            acc[i] += row[i + 2] or 0
        acc[4] += (row[2] or 0) * (row[6] or 0)
    return [(*v[:4], v[4] / v[0] if v[0] else 0.0) for v in vectors.values()]


def _rows_say(facade, state):
    """True when this runtime's rows reproduce the baseline within 2%, False when the
    ledger proves it counted another runtime's rows, "differs" when the rows hold every
    session of an install baseline and give under half or over twice its tokens (a
    later recount or backfill does that to an honest one too), None when they say
    nothing. A session count alone proves nothing."""
    try:
        if not facade.TRENDS_DB.exists():
            return None
        conn = facade._init_trends_db()
        try:
            facade.ensure_activity_view(conn)
            try:
                said = _compare_rows(facade, conn, state)
            except (ValueError, TypeError, KeyError, AttributeError):
                said = None
            return said if said is True else False if counted_leaked(facade, conn, state) else said
        finally:
            conn.close()
    except sqlite3.Error:
        return _undated_foreign(facade)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def counted_leaked(facade, conn, state):
    """True when the ledger proves `state` counted Claude rows booked to this runtime:
    its window holds some, and the runtime's own sessions there are too few to make up
    the number it counted."""
    own, metrics, window = own_rows_sql(facade), state.get("metrics"), state.get("window")
    if not own or not (window or state.get("month")):
        return False
    if isinstance(window, dict):
        where, params = "date BETWEEN ? AND ? ", (window["start"], window["end"])
    elif window:
        where, params = "date BETWEEN ? AND ? ", tuple(window)
    else:
        where, params = "date LIKE ? ", (state["month"] + "%",)
    counted = int((metrics.get("sessions") if isinstance(metrics, dict) else window.get("sessions_total")) or 0)
    # A month anchor counts delegated rows, an install baseline does not.
    kind = "" if isinstance(metrics, dict) else "AND COALESCE(is_sidechain,0)=0 "
    every, mine = (conn.execute(
        "SELECT COUNT(DISTINCT id) FROM session_activity WHERE input_tokens IS NOT NULL " + kind
        + "AND " + where + clause, params).fetchone()[0] for clause in ("", own))
    return mine < counted <= every


def _undated_foreign(facade):
    """False when the ledger has no dates to place a window in and holds another
    runtime's rows, None otherwise (a locked ledger says nothing)."""
    own = own_rows_sql(facade)
    try:
        conn = sqlite3.connect(str(facade.TRENDS_DB))
        try:
            if not own or "date" in {row[1] for row in conn.execute("PRAGMA table_info(session_log)")}:
                return None
            every, mine = (conn.execute("SELECT COUNT(*) FROM session_log WHERE 1 " + clause).fetchone()[0]
                           for clause in ("", own))
            return False if mine < every else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _compare_rows(facade, conn, state):
    if isinstance(state.get("metrics"), dict):
        old, window = state["metrics"], state.get("window")
        where, params = (("AND date BETWEEN ? AND ?", tuple(window)) if window
                         else ("AND date LIKE ?", (state["month"] + "%",)))
        now = facade._price_parent_window(conn, where, params, facade._load_pricing_tier(),
                                          include_sidechains=True, baseline=True)
        if not now or not 0 < old["sessions"] <= now["sessions"]:
            return None
        return all(old[k] > 0 and abs(now[k] - old[k]) <= _REBUILD_TOLERANCE * old[k]
                   for k in ("tokens", "flat_usd")) or None
    window, typical = state["window"], state["typical_session"]
    rows = window_rows(conn.execute(
        "SELECT date,id,input_tokens,output_tokens,cache_create_5m_tokens,cache_create_1h_tokens,cache_hit_rate "
        "FROM session_activity WHERE input_tokens IS NOT NULL AND COALESCE(is_sidechain,0)=0 "
        "AND substr(date,1,10) BETWEEN ? AND ? " + own_rows_sql(facade), (window["start"], window["end"])).fetchall())
    if not 0 < int(window["sessions_total"]) <= len(rows):
        return None
    now = facade._winsorized_mean_session(rows)[0]
    old = [float(typical[k]) for k in ("fresh_input", "cache_write", "cache_read", "output")]
    if not 0 < sum(old) <= 2 * sum(now) or sum(now) > 2 * sum(old):
        return "differs"
    return all(abs(a - b) <= max(1.0, _REBUILD_TOLERANCE * b) for a, b in zip(now, old)) or None


def keep_copy(path, tag):
    """True when the bytes of `path` are verified in a file of their own beside it, "<stem>.<tag>"
    or, when that holds something else, "<stem>.<tag>.2" and on. Follows no link, replaces nothing."""
    data = path.read_bytes()
    for n in range(1, 100):
        keep = path.with_name("%s.%s%s%s" % (path.stem, tag, "" if n == 1 else ".%d" % n, path.suffix))
        try:
            fd = os.open(str(keep), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            if not keep.is_symlink() and keep.is_file() and keep.read_bytes() == data:
                return path.read_bytes() == data
            continue
        done = False
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            done = keep.read_bytes() == data
        finally:
            if not done:
                keep.unlink()
        return done and path.read_bytes() == data
    return False


def park_foreign(facade, path):
    """Before a baseline file is replaced, keep a copy of one this runtime cannot claim.

    True when the file may be replaced: nothing needs keeping, or its copy is verified."""
    try:
        try:
            state = facade.json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return True
        except ValueError:
            state = None
        stamp = state.get("runtime") if isinstance(state, dict) else None
        if stamp == getattr(facade, "detect_runtime", lambda: "claude")() or stamp is None and owner(facade, state) is True:
            return True
        safe = "".join(c for c in str(stamp or "unstamped") if c.isalnum() or c in "-_")[:32] or "unknown"
        return keep_copy(path, safe)
    except (OSError, TypeError, AttributeError):
        return False
