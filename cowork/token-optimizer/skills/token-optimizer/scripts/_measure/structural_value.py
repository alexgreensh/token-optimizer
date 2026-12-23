"""Value setup trims per request, per day, at each request's own model card.

For every trim of S tokens and every billed request in a session where the
trimmed component loads (scope), that started after the trim and before the
item came back:

  * each call is valued at S times its own model's cache-read rate, or at the
    cache-write rate it paid where it is shown to have written that text (setup_writes).

Claims have a day but no timestamp. Calls on the trim day in a session that
started earlier are excluded because their order cannot be established.

Requests come from usage_request_claims (one row per deduplicated request,
with model, day and cache class), joined to session_log through the claim
owner (the session UUID). Sub-agent requests are claimed under their parent
session and are counted: sub-agent transcripts carry the skill listing and
the CLAUDE.md / MEMORY.md instructions (checked on transcripts, U3 report).

This replaces the snapshot-delta formula, which priced reads on the generic
family card and multiplied the write term by ALL cache writes in the window.
"""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from datetime import datetime, timedelta

from . import _compat, dated_cards, own_price_card, structural_dedupe as dedupe, run_memo, setup_writes, trim_truth


def _hash63(text):
    digest = hashlib.blake2b(str(text).encode("utf-8", "replace"), digest_size=8).digest()
    return int.from_bytes(digest, "big") >> 1


def local_prefixes(home):
    """(home_key, claude_key): project-key encodings of HOME and ~/.claude."""
    enc = "".join(c if c.isalnum() else "-" for c in str(home))
    return enc, enc + "--claude"


def cloud_sessions(conn):
    """Sessions proven to have run elsewhere: their ledger rows were rebuilt from
    the transcript (origin transcript_backfill), as in session_effect."""
    out = set()
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("savings_events", "compression_events"):
            if table in names and "origin" in {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}:
                out.update(r[0] for r in conn.execute(
                    "SELECT DISTINCT session_uuid FROM %s WHERE origin = 'transcript_backfill' "
                    "AND session_uuid IS NOT NULL" % table))
    except Exception:
        pass
    return out


def proven_foreign(uuid, path, cloud):
    """True only on evidence the session did not load this machine's setup:
    it ran in the cloud, or it is a benchmark-harness session (own fixture home)."""
    from . import fixture_context
    return bool(uuid and uuid in cloud) or fixture_context.benchmark_path(path)


def scope_matches(scope, project, home):
    """Does a component with this scope load in a session of this project?

    "global" loads in every session on this machine, wherever its cwd is
    (/workspace, /mnt, D:\\, ~/.claude ...): only proven-foreign sessions are
    left out, by load_sessions, never by directory name.
    """
    project = project or ""
    if scope == "global":
        return True
    if scope.startswith("project:"):
        return project == scope[len("project:"):]
    if scope.startswith("tree:"):
        key = scope[len("tree:"):]
        return project == key or (project.startswith(key + "-") and trim_truth.runs_below(key, project, home) is True)
    return False


def _session_start(metrics_json, first_day):
    """Epoch of the session's first activity; else the start of its first day."""
    try:
        metrics = json.loads(metrics_json or "{}")
        firsts = [float(v.get("first")) for v in metrics.values()
                  if isinstance(v, dict) and v.get("first") is not None]
        if firsts:
            return min(firsts)
    except (ValueError, TypeError, AttributeError):
        pass
    if first_day:
        try:
            return datetime.strptime(str(first_day)[:10], "%Y-%m-%d").timestamp()
        except ValueError:
            return None
    return None


def load_sessions(conn, canonical=None):
    """owner_hash -> (project, start_epoch, foreign), one canonical row per real
    session: copies of a session (uuid, else first request) resolve to the most
    complete one, so scope comes from a single row (see structural_dedupe)."""
    out = {}
    if canonical is None:
        cloud = cloud_sessions(conn)
        canonical = dedupe.canonical_sessions(conn, lambda uuid, path: proven_foreign(uuid, path, cloud))
    _, canon = canonical
    for path, win in canon.items():
        value = (win["project"] or "", _session_start(win["metrics"], win["first_day"] or win["date"]),
                 win["foreign"])
        for key in (win["uuid"], path):
            if key:
                out[_hash63(key)] = value
    return out


def load_requests(conn, start_day, end_day):
    try:
        return run_memo.conn_memo("requests", conn, (start_day, end_day), lambda: tuple(conn.execute(
            "SELECT owner_hash, day, model, calls, cr, cc, cc_1h, cc_5m, inp FROM usage_request_claims "
            "WHERE day >= ? AND day <= ?", (start_day, end_day)).fetchall()), latest=True)
    except Exception:
        return []


def load_groups(conn, start_day, end_day, limits):
    """(owner_hash, day, model, largest prompt, calls to credit, claim rows) per
    session, day, model and side of each prompt limit. A trim is worth the same
    on every request of a group, and a year of requests makes few groups: they
    are read once for all windows."""
    prompt = "COALESCE(cr,0) + COALESCE(cc,0) + COALESCE(inp,0)"
    sides = "".join(", %s > %d" % (prompt, limit) for limit in limits)
    try:
        groups = run_memo.conn_memo("request-groups", conn, tuple(limits), lambda: tuple(conn.execute(
            "SELECT owner_hash, day, model, MAX(%s), SUM(CASE WHEN calls IS NULL THEN 1 WHEN calls > 0 THEN calls "
            "ELSE 0 END), COUNT(*) FROM usage_request_claims WHERE day IS NOT NULL "
            "GROUP BY owner_hash, day, model%s" % (prompt, sides)).fetchall()), latest=True)
    except Exception:
        return []
    return [g for g in groups if start_day <= g[1] <= end_day]


def _requests(conn, start_day, end_day, card_fn):
    """Requests in the window, grouped when the card says at which prompt sizes its
    price can change; one by one for a card that does not."""
    limits = getattr(card_fn, "limits", None)
    if limits is not None:
        return load_groups(conn, start_day, end_day, limits)
    return [(owner, day, model, (cr or 0) + (cc or 0) + (inp or 0), dedupe.request_weight(calls), 1)
            for owner, day, model, calls, cr, cc, _1h, _5m, inp in load_requests(conn, start_day, end_day)]


def _price(card, s, cr, cc, cc_1h, cc_5m, wrote=False):
    """(read_tokens, write_tokens, read_usd, write_1h_usd, write_5m_usd) for one request and
    S trimmed tokens. wrote: this request is shown to have written the setup text (setup_writes)."""
    if wrote:
        return (0, s, 0.0) + setup_writes.price(card, s, cc, cc_1h)
    return s, 0, s * float(card.get("cache_read", 0) or 0) / 1e6, 0.0, 0.0


def value_trims(conn, trims, start_day, end_day, card_fn, home, projected=False, sessions=None, observed=None):
    """Per-trim and per-day value over [start_day, end_day] (local days).

    projected=True values each still-open trim as if it held for the whole
    window (the forward run-rate); realized values only sessions that started
    inside the trim's life. Returns {"trims": {id: {...}}, "days": {...},
    "requests": n, "unmatched_requests": n, "unpriced_tokens": n}.

    A request counts at the cache-read price, and at the cache-write price it paid where it is shown
    to have written the setup text. observed: {owner hash: first-call observation} (setup_step).
    """
    sessions = load_sessions(conn) if sessions is None else sessions
    rows = _requests(conn, start_day, end_day, card_fn)
    per = {t["id"]: {"read_tokens": 0, "write_tokens": 0, "usd": 0.0, "read_usd": 0.0,
                     "write_1h_usd": 0.0, "write_5m_usd": 0.0, "requests": 0,
                     "unpriced_tokens": 0} for t in trims}
    days = {}
    unmatched = 0
    live = [t for t in trims if t.get("tokens", 0) > 0 and not (projected and t.get("closed_at"))]
    by_scope = {}
    for t in live:
        by_scope.setdefault(t["scope"], []).append(t)
    trim_days = {} if projected else {
        t["id"]: (datetime.fromtimestamp(t["ts_epoch"]).strftime("%Y-%m-%d"),
                  datetime.fromtimestamp(t["closed_epoch"]).strftime("%Y-%m-%d")
                  if t.get("closed_epoch") is not None else None)
        for t in live
    }
    # The forward run-rate uses the current card; a past request its own day's.
    card_at = (None if projected else getattr(card_fn, 'on_day', None)) or (lambda model, prompt, _day: card_fn(model, prompt))
    scope_cache = {}
    price_cache = {}

    def holds(t, sess, day):
        """Was the trim in force for this session's requests on this day?"""
        project, start, foreign = sess
        if (foreign and t["scope"] == "global") or not scope_matches(t["scope"], project, home):
            return False
        if projected:
            return True
        trim_day, closed_day = trim_days[t["id"]]
        return not (day < trim_day or (day == trim_day and (start is None or start < t["ts_epoch"]))
                    or (closed_day is not None and day >= closed_day))

    for owner, day, model, prompt, n, claims in rows:
        sess = sessions.get(owner)
        if sess is None:
            unmatched += claims
            continue
        project, start, foreign = sess
        card = card_at(model, prompt, day)
        cache_read = float(card.get("cache_read", 0) or 0) if card is not None else None
        if not n:
            continue  # duplicate share of a request another session copy already owns
        for scope, group in by_scope.items():
            if foreign and scope == "global":
                continue
            key = (scope, project)
            if key not in scope_cache:
                scope_cache[key] = scope_matches(scope, project, home)
            if not scope_cache[key]:
                continue
            for t in group:
                if not projected:
                    trim_day, closed_day = trim_days[t["id"]]
                    if day < trim_day or (day == trim_day and (start is None or start < t["ts_epoch"])):
                        continue
                    if closed_day is not None and day >= closed_day:
                        continue
                acc = per[t["id"]]
                if card is None:
                    acc["unpriced_tokens"] += t["tokens"] * n
                    continue
                price_key = (t["tokens"], cache_read)
                if price_key not in price_cache:
                    price_cache[price_key] = _price(card, t["tokens"], prompt, 0, 0, 0)
                    if any(price_cache[price_key][i] for i in (1, 3, 4)):  # writes are priced one by one, below
                        raise RuntimeError("structural pricing by group assumes no cache-write savings")
                r, w, ur, u1, u5 = price_cache[price_key]
                if not (r or w):
                    continue
                usd = ur + u1 + u5
                acc["read_tokens"] += r * n
                acc["usd"] += usd * n
                acc["requests"] += n
                d = days.setdefault(day, {"tokens": 0, "usd": 0.0})
                d["tokens"] += (r + w) * n
                d["usd"] += usd * n
    for acc in per.values():
        acc["read_usd"] = acc["usd"]
    observed = observed or {}
    for owner, written in setup_writes.candidates(conn, observed).items():
        sess = sessions.get(owner)
        limits = {t["id"]: setup_writes.limit(observed.get(owner), t["component"], t["tokens"]) for t in live} if sess else {}
        if not any(limits.values()):
            continue
        for day, model, n, cr, cc, one_hour, prompt in written:
            if not start_day <= day <= end_day:
                continue
            for t in live:
                if not (setup_writes.wrote(limits[t["id"]], cr, cc)
                        and holds(t, sess, day)):
                    continue
                card = card_at(model, prompt, day)
                if card is None:
                    continue
                as_read = _price(card, t["tokens"], cr, cc, one_hour, 0)[2]
                _, w, _, u1, u5 = _price(card, t["tokens"], cr, cc, one_hour, 0, wrote=True)
                acc = per[t["id"]]
                acc["read_tokens"] -= w * n
                acc["write_tokens"] += w * n
                acc["read_usd"] -= as_read * n
                acc["write_1h_usd"] += u1 * n
                acc["write_5m_usd"] += u5 * n
                acc["usd"] += (u1 + u5 - as_read) * n
                days.setdefault(day, {"tokens": 0, "usd": 0.0})["usd"] += (u1 + u5 - as_read) * n
    for acc in per.values():
        for k in ("usd", "read_usd", "write_1h_usd", "write_5m_usd"):
            acc[k] = round(acc[k], 4)
    for d in days.values():
        d["usd"] = round(d["usd"], 4)
    return {"trims": per, "days": dict(sorted(days.items())), "requests": sum(row[5] for row in rows),
            "unmatched_requests": unmatched,
            "unpriced_tokens": sum(a["unpriced_tokens"] for a in per.values())}


def window(days, now=None):
    now = now or datetime.now()
    end = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=max(1, int(days or 30)) - 1)).strftime("%Y-%m-%d")
    return start, end


def card_resolver(f=None):
    f = f or _compat.facade()
    tier_data = f.PRICING_TIERS.get(f._load_pricing_tier(), f.PRICING_TIERS.get("anthropic", {}))
    limits = tuple(sorted({int(getattr(f, name, 200_000) or 200_000) for name in (
        "ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD", "OPENAI_LONG_CONTEXT_INPUT_THRESHOLD",
        "GEMINI_LONG_CONTEXT_INPUT_THRESHOLD")}))
    cache = {}

    def on_day(model, prompt_tokens, day):
        """Exact card for the model at this request's prompt size (long-context
        cards apply above the threshold) on that day; None for an unpriced model."""
        key = (model, bisect_left(limits, int(prompt_tokens or 0)), day)
        if key not in cache:
            try:
                cache[key] = f._counted_exact_card(model, tier_data, prompt_tokens=int(prompt_tokens or 0), as_of=day)
            except Exception:
                cache[key] = None
        return cache[key]

    def card(model, prompt_tokens):
        return on_day(model, prompt_tokens, dated_cards.today(f))
    card.on_day, card.limits = on_day, limits
    return card


def call_coverage(conn, start_day):
    """Disclosure kept from the old formula: session-days with no dated call
    evidence make every call count a lower bound."""
    try:
        f = _compat.facade()
        f.ensure_activity_view(conn)
        row = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN COALESCE(api_calls_known,0)=0 THEN 1 ELSE 0 END),0) "
            "FROM session_activity WHERE date >= ? " + own_price_card.own_rows_sql(f), (start_day,)).fetchone()
        unknown = int(row[0] or 0)
    except Exception:
        unknown = 0
    return {"api_calls_complete": unknown == 0, "api_calls_unknown_days": unknown}
