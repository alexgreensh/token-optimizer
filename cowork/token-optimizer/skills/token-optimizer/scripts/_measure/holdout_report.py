"""Control-group comparison for the holdout (see holdout.py). Read-only.

The legacy dashboard uses two unpaired arms of sessions: control and treatment
(hooks acted). Nothing is shown until each arm has at least ``MIN_SESSIONS``
sessions of at least ``MIN_CALLS`` API calls, because anything smaller is noise
presented as a result. Intervals: a Wilson interval for a share of sessions,
and a plain percentile bootstrap (fixed seed, resampling sessions within each
arm independently) for means and for the treatment-minus-control difference.
The opt-in trial below resamples whole matched jobs instead. It never filters
short attempts or uses per-call efficiency as evidence of savings.

Metrics per arm: API calls per session; input + output tokens per call (a
dollar figure needs the pricing layer and is a follow-up, labelled as tokens
here); the share of sessions with at least one archive re-expand. Only counts
and aggregates leave this module.
"""
import json
import math
import random
import sqlite3
import statistics
from contextlib import closing
from pathlib import Path

MIN_SESSIONS = 30
MIN_CALLS = 10
BOOTSTRAP_RESAMPLES = 2000
SEED = 1729
CONFIDENCE = 0.95


def wilson(k, n, confidence=CONFIDENCE):
    """Wilson score interval for k of n: (point, low, high). n must be positive."""
    z = statistics.NormalDist().inv_cdf((1.0 + confidence) / 2.0)
    z2, point = z * z, k / n
    denom = 1.0 + z2 / n
    center = (point + z2 / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt(point * (1.0 - point) / n + z2 / (4.0 * n * n))
    # At k == 0 the lower bound is exactly 0 and at k == n the upper bound is exactly 1; the two
    # terms cancel only up to float rounding, which differs by platform (2.8e-17 on Linux and Windows).
    low = 0.0 if k == 0 else max(0.0, center - half)
    high = 1.0 if k == n else min(1.0, center + half)
    return point, low, high


def _quantile(sorted_values, q):
    pos = q * (len(sorted_values) - 1)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def bootstrap_mean(values, resamples=BOOTSTRAP_RESAMPLES, seed=SEED, confidence=CONFIDENCE):
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    tail = (1.0 - confidence) / 2.0
    return sum(values) / n, _quantile(means, tail), _quantile(means, 1.0 - tail)


def bootstrap_diff(control, treatment, resamples=BOOTSTRAP_RESAMPLES, seed=SEED, confidence=CONFIDENCE):
    """Mean(treatment) - mean(control) with a percentile interval; arms resampled independently."""
    rng = random.Random(seed)
    nc, nt = len(control), len(treatment)
    diffs = sorted(sum(treatment[rng.randrange(nt)] for _ in range(nt)) / nt
                   - sum(control[rng.randrange(nc)] for _ in range(nc)) / nc
                   for _ in range(resamples))
    tail = (1.0 - confidence) / 2.0
    return (sum(treatment) / nt - sum(control) / nc), _quantile(diffs, tail), _quantile(diffs, 1.0 - tail)


def _empty(enabled=False, why=None):
    out = {"available": True, "ready": False, "enabled": enabled,
           "arms": {"control": 0, "treatment": 0}, "needed": MIN_SESSIONS, "min_calls": MIN_CALLS}
    if why:
        out["why"] = why
    return out


def _sessions(db_path):
    """[(arm, api_calls, tokens, reexpanded)] for non-sidechain sessions in an arm."""
    path = Path(db_path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "holdout_sessions" not in tables:
            return None
        if "session_log" not in tables:
            return [(arm, None, None, False) for (arm,) in conn.execute(
                "SELECT arm FROM holdout_sessions WHERE arm IN ('control','treatment')")]
        reexpanded = set()
        if "savings_events" in tables:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(savings_events)")}
            # The archive writer can create this table before measure adds
            # session_uuid. Both columns can exist while only one is populated.
            for key in ("session_uuid", "session_id"):
                if key in columns:
                    reexpanded.update(r[0] for r in conn.execute(
                        "SELECT DISTINCT " + key + " FROM savings_events "
                        "WHERE event_type='tool_archive_reexpand'"))
        rows = conn.execute(
            "SELECT h.arm, h.session_uuid, MAX(s.api_calls), MAX(s.input_tokens + s.output_tokens) "
            "FROM holdout_sessions h LEFT JOIN session_log s ON s.session_uuid = h.session_uuid "
            "AND COALESCE(s.is_sidechain, 0) = 0 WHERE h.arm IN ('control', 'treatment') "
            "GROUP BY h.arm, h.session_uuid").fetchall()
    return [(arm, calls, tokens, uuid in reexpanded) for arm, uuid, calls, tokens in rows]


def collect(db_path, min_sessions=MIN_SESSIONS, min_calls=MIN_CALLS, resamples=BOOTSTRAP_RESAMPLES):
    """Arm comparison, or the not-ready state. A missing table means the holdout never ran."""
    if db_path is None or not Path(db_path).is_file():
        return _empty()
    try:
        rows = _sessions(db_path)
    except (sqlite3.Error, OSError, ValueError):
        return {"available": False, "ready": False, "why": "ledger unreadable"}
    if rows is None:
        return _empty()
    arms = {"control": [], "treatment": []}
    for arm, calls, tokens, reexp in rows:
        if calls and calls >= min_calls and tokens is not None:
            arms[arm].append((calls, tokens / calls, 1.0 if reexp else 0.0))
    counts = {k: len(v) for k, v in arms.items()}
    out = _empty(enabled=True)
    out.update(arms=counts, needed=min_sessions, min_calls=min_calls)
    # Keep the historical per-call chart and its sample cutoffs separate
    # from every assigned attempt, including exits before a first API call.
    out["assigned"] = {a: _totals([{"calls": calls, "tokens": tokens, "status": "unknown"}
                                  for arm, calls, tokens, _ in rows if arm == a]) for a in arms}
    if min(counts.values()) < min_sessions:
        return out
    metrics = {}
    for name, idx in (("calls_per_session", 0), ("tokens_per_call", 1), ("reexpand_rate", 2)):
        per_arm = {a: [r[idx] for r in v] for a, v in arms.items()}
        entry = {a: dict(zip(("mean", "low", "high"),
                             bootstrap_mean(per_arm[a], resamples) if name != "reexpand_rate"
                             else wilson(sum(per_arm[a]), len(per_arm[a]))))
                 for a in arms}
        entry["difference"] = dict(zip(("mean", "low", "high"),
                                       bootstrap_diff(per_arm["control"], per_arm["treatment"], resamples)))
        metrics[name] = entry
    out.update(ready=True, metrics=metrics, interval=CONFIDENCE)
    return out


OUTCOMES = ("success", "failure", "abandoned", "timeout", "dropped", "blocked", "unknown")
COUNTS = ("calls", "input", "output", "cache_read", "write_5m", "write_1h", "write_unknown",
          "child_tokens", "required", "requested", "executed", "denied", "delivered",
          "expanded", "retried", "accepted", "fresh")


def _number(row, field):
    value = row.get(field)
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def usd_difference(before, after):
    # Older ledger rows summed prices in transcript order. One float step
    # between two totals cannot establish a change in cost.
    delta = before - after
    return 0.0 if abs(delta) <= max(math.ulp(before), math.ulp(after)) else delta


def _totals(rows):
    out = {status: sum(row.get("status") == status for row in rows) for status in OUTCOMES}
    n = len(rows)
    out.update(attempts=n, completion_rate=out["success"] / n if n else None,
               drop_rate=out["dropped"] / n if n else None)
    for key in (*COUNTS, "tokens", "elapsed_ms", "usd"):
        values = [_number(r, key) for r in rows]
        total = math.fsum if key == "usd" else sum
        out[key] = total(values) if n and None not in values else None
        if key in ("tokens", "usd"):
            out[key + "_per_attempt"] = out[key] / n if out[key] is not None else None
            out[key + "_per_success"] = (out[key] / out["success"]
                                         if out[key] is not None and out["success"] else None)
    return out


def compare_pairs(attempts, resamples=BOOTSTRAP_RESAMPLES):
    """Compare one fixed window. A partial pair never becomes a zero-cost win."""
    groups = {}
    rows = list(attempts)
    for row in rows:
        if row.get("pair_id") is not None:
            groups.setdefault(row["pair_id"], []).append(row)
    pairs = []
    matched = set()
    for group in groups.values():
        arms = {row.get("arm"): row for row in group}
        if len(group) == 2 and set(arms) == {"control", "treatment"}:
            pairs.append((arms["control"], arms["treatment"]))
            matched.update(map(id, group))
    n = len(pairs)
    off, on = [a for a, _ in pairs], [b for _, b in pairs]
    result = dict(pairs=n, control=_totals(off), treatment=_totals(on),
                  unpaired=len(rows) - 2 * n, attempts=len(rows),
                  unmatched={arm: _totals([r for r in rows if id(r) not in matched and r["arm"] == arm])
                             for arm in ("control", "treatment")},
                  partial=sum(bool(r.get("partial")) for r in rows),
                  crossovers=sum(bool(r.get("crossover")) for r in rows),
                  individual=[{arm: {key: row.get(key) for key in
                                     ("status", "tokens", "usd", "elapsed_ms", *COUNTS)}
                               for arm, row in (("control", a), ("treatment", b))}
                              for a, b in pairs])
    for key, label in (("tokens", "token"), ("elapsed_ms", "elapsed"), ("usd", "usd")):
        values = [(_number(a, key), _number(b, key)) for a, b in pairs]
        known = [(a, b) for a, b in values if a is not None and b is not None]
        diffs = [usd_difference(a, b) if key == "usd" else a - b for a, b in known]
        changes = [-100 * diff / a for (a, _), diff in zip(known, diffs) if a > 0]
        result["missing_" + key] = n - len(diffs)
        result[label + "_ratios"] = len(changes)
        result["median_" + label + "_change_pct"] = statistics.median(changes) if changes else None
        total = math.fsum if key == "usd" else sum
        observed = total(diffs) if diffs else None
        result["observed_net_" + key] = observed
        result["net_" + key] = observed if len(diffs) == n else None
        result[label + "_mean_savings_95"] = (bootstrap_mean(diffs, resamples)[1:]
                                             if len(diffs) >= 2 else None)

    # Losing a required call is harm even when no recovery was attempted.
    quality_loss = any(r.get("status") in ("blocked", "dropped") for r in rows
                       if r.get("arm") == "treatment") or any(
        a.get("status") == "success" and b.get("status") in ("failure", "timeout", "abandoned")
        for a, b in pairs)
    slower = (result["median_elapsed_change_pct"] or 0) > 0 or (result["observed_net_elapsed_ms"] or 0) < 0
    complete = (n == MIN_SESSIONS and not result["unpaired"] and not result["partial"]
                and not result["crossovers"] and result["token_ratios"] == n
                and not result["missing_usd"]
                and result["elapsed_ratios"] == n and all(r.get("status") == "success" for r in rows))
    loss = any((result["observed_net_" + key] or 0) < 0 for key in ("tokens", "usd"))
    if loss or quality_loss:
        verdict = "harm"
    elif complete and not slower and result["token_mean_savings_95"][0] > 0:
        verdict = "savings"
    else:
        verdict = "inconclusive"
    result.update(verdict=verdict, quality_loss=quality_loss, slower=slower)
    return result


def _signed_usd(amount):
    # Even one additional token can cost less than the usual display unit.
    return format(amount, "+.4g" if 0 < abs(amount) < 0.0001 else "+.4f")


def format_pairs(result):
    n, on, off = result["pairs"], result["treatment"], result["control"]
    net = result["net_tokens"]
    pct = result["median_token_change_pct"]
    elapsed = result["median_elapsed_change_pct"]
    parts = ["Local A/B " + result["verdict"]]
    if result.get("cohort"):
        parts.append("%s %s" % (result["feature"], result["cohort"]))
    if result.get("paused"):
        parts.append("paused for " + result["paused"])
    parts.append("%d pairs" % n)
    if n:
        parts.extend(["%d/%d dropped with TO vs %d/%d without" % (on["dropped"], n, off["dropped"], n),
                      "%d vs %d completed" % (on["success"], off["success"]),
                      "net {:+,} tokens".format(net) if net is not None else "net tokens unknown"])
    if result["net_usd"] is not None:
        parts.append("net %s API USD" % _signed_usd(result["net_usd"]))
    for key, unit in (("tokens", "tokens"), ("usd", "API USD")):
        missing = result["missing_" + key]
        if missing:
            measured = result["observed_net_" + key]
            if measured is not None:
                value = _signed_usd(measured) if key == "usd" else "{:+,}".format(measured)
                parts.append("observed %s %s across %d/%d pairs" % (value, unit, n - missing, n))
            elif key == "usd":
                parts.append("net API USD unknown")
    if pct is not None:
        parts.append("median %+.3g%% tokens" % pct)
    if elapsed is not None:
        parts.append("median %.3g%% %s" % (abs(elapsed), "slower" if elapsed > 0 else "faster")
                     if elapsed else "same median time")
    if result["unpaired"]:
        parts.append("%d unpaired" % result["unpaired"])
        for arm, label in (("treatment", "with TO"), ("control", "without TO")):
            unmatched = result["unmatched"][arm]
            if unmatched["attempts"]:
                parts.append("%s %s" % (", ".join("%d %s" % (unmatched[k], k)
                                                 for k in OUTCOMES if unmatched[k]), label))
    if result["partial"] or result["crossovers"]:
        parts.append("%d partial, %d crossovers" % (result["partial"], result["crossovers"]))
    return ", ".join(parts)


def _usage_counts(usage):
    if not isinstance(usage, dict):
        raise ValueError("Missing usage")
    creation = usage.get("cache_creation") or {}
    if not isinstance(creation, dict):
        raise ValueError("Invalid cache write breakdown")
    parts = {
        "input": usage.get("input_tokens"), "output": usage.get("output_tokens"),
        "cache_read": usage.get("cache_read_input_tokens", 0),
        "write_5m": creation.get("ephemeral_5m_input_tokens", usage.get("ephemeral_5m_input_tokens", 0)),
        "write_1h": creation.get("ephemeral_1h_input_tokens", usage.get("ephemeral_1h_input_tokens", 0)),
        "write": usage.get("cache_creation_input_tokens", 0),
    }
    if any(type(x) is not int or x < 0 for x in parts.values()):
        raise ValueError("Incomplete provider token counts")
    return parts


def _merge_snapshot(group, key, snapshot):
    """Streaming snapshots are cumulative, including copies in parent logs."""
    if key not in group:
        group[key] = snapshot
        return
    entry = group[key]
    if entry["model"] != snapshot["model"]:
        raise ValueError("Conflicting request models")
    for field, value in snapshot["counts"].items():
        entry["counts"][field] = max(entry["counts"][field], value)
    entry["child"] |= snapshot["child"]


def read_usage(paths, facade, *, include_aliases=False):
    """Offline Claude JSONL import. Never persist a path, text, argument or tool result."""
    from holdout import _digest
    from .dated_cards import utc_day
    requests, sessions = {}, set()
    messages, aliases = {}, {}
    sources = {}
    for path in map(Path, paths):
        sources.setdefault(path, False)
        for child in (path.with_suffix("") / "subagents").glob("*.jsonl"):
            sources[child] = True
    first_model = None
    incomplete = False
    for path, child in sources.items():
        with path.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("Invalid transcript event")
                sid = row.get("sessionId")
                if sid and not child and not row.get("isSidechain"):
                    sessions.add(_digest(sid))
                if row.get("type") != "assistant":
                    continue
                msg = row.get("message")
                if not isinstance(msg, dict):
                    raise ValueError("Invalid assistant message")
                if msg.get("model") == "<synthetic>":
                    continue
                request, message = row.get("requestId"), msg.get("id")
                if not request and not message:
                    raise ValueError("Missing provider request identity")
                model = msg.get("model")
                side = child or bool(row.get("isSidechain"))
                if not side and not first_model and model:
                    first_model = _digest(model)
                usage = msg.get("usage")
                counts = _usage_counts(usage)
                if ("cache_read_input_tokens" not in usage or
                        ("cache_creation_input_tokens" not in usage and not usage.get("cache_creation"))):
                    incomplete = True
                day = utc_day(row.get("timestamp"))
                snapshot = dict(counts=counts, day=day, model=model, child=side)
                if request:
                    key = _digest(request)
                    _merge_snapshot(requests, key, snapshot)
                    if message:
                        aliases.setdefault(_digest(message), set()).add(key)
                else:
                    _merge_snapshot(messages, _digest(message), snapshot)

    # A linking snapshot may come last or live in the child transcript.
    # Preserve distinct billed retries. Never guess which retry owns an
    # ambiguous, message-only snapshot.
    for message, snapshot in messages.items():
        owners = aliases.get(message, ())
        if len(owners) > 1:
            raise ValueError("Ambiguous provider request identity")
        _merge_snapshot(requests, next(iter(owners), message), snapshot)

    totals = dict.fromkeys(("input", "output", "cache_read", "write_1h", "write_5m",
                            "write_unknown", "child_tokens", "tokens"), 0)
    prices = []
    for item in requests.values():
        counts = item["counts"]
        writes = counts.pop("write")
        split = counts["write_5m"] + counts["write_1h"]
        if writes and split > writes:
            raise ValueError("Conflicting cache write counts")
        counts["write_unknown"] = max(0, writes - split)
        for field, value in counts.items():
            totals[field] += value
        tokens = sum(counts.values())
        totals["tokens"] += tokens
        if item["child"]:
            totals["child_tokens"] += tokens
        model, day = item["model"], item["day"]
        if prices is None:
            continue
        if (not day or not model or not facade or counts["write_unknown"]
                or not facade._is_priced_model(model)):
            prices = None
        else:
            prices.append(facade._get_model_cost(
                model, counts["input"], counts["output"], counts["cache_read"], split,
                cache_create_1h=counts["write_1h"], cache_create_5m=counts["write_5m"],
                per_request=True, as_of=day))
    price = math.fsum(prices) if prices is not None else None
    totals.update(calls=len(requests), usd=price, first_model=first_model)
    if not requests or incomplete:
        # Absent usage or missing cache counters cannot establish a free task.
        totals = {"tokens": None, "calls": len(requests) if sessions else None,
                  "usd": None, "first_model": first_model}
    # Reserve both identifiers against replay in another job, but bill once.
    identities = set(requests)
    if include_aliases:
        identities.update(aliases)
    return totals, identities, sessions


def trial_rows(db):
    for row in db.execute("SELECT * FROM jobs ORDER BY rowid"):
        out = dict(row)
        out.update(json.loads(out.pop("evidence") or "{}"))
        yield out


def trials(path=None, resamples=BOOTSTRAP_RESAMPLES):
    """Only opaque cohort labels and aggregate or per-pair measures leave here."""
    from holdout import trial_path
    path = Path(path) if path is not None else trial_path()
    if not path.is_file():
        return []
    groups = {}
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
        db.row_factory = sqlite3.Row
        paused = {row["job"]: row["reason"] for row in db.execute("SELECT * FROM paused WHERE active=1")}
        for row in trial_rows(db):
            groups.setdefault(row["cohort"], []).append(row)
    reports = []
    for key, rows in groups.items():
        result = compare_pairs(rows, resamples)
        result.update(cohort=key[:12], runtime=rows[0]["runtime"], feature=rows[0]["feature"],
                      tool_id=rows[0]["tool"][:12],
                      paused=next((paused[r["job"]] for r in rows if r["job"] in paused), None))
        reports.append(result)
    return sorted(reports, key=lambda r: (not r["paused"], r["verdict"] != "harm"))
