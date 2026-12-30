"""The card in force on the day something happened.

A list price that steps on a date (prices.json "dated") must never change what a
past request or a past saving was worth. Callers pass the day they stored, as a
local "YYYY-MM-DD..." string, an ISO string with an offset, a UTC-naive datetime
or an epoch. Without a usable day the cheaper card applies, never the dearer.
A model with no dated step never reaches any of this: its rate is returned as is.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone

UNKNOWN_DAY_BASIS = "day unknown: priced at the cheaper of the model's dated cards"
UNDATED = ""  # as_of for historical usage that names no day: the cheaper card, never the clock
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_OFFSET = re.compile(r"(?:[Zz]|[+-]\d{2}:?\d{2})$")
# One grammar on every Python and in TypeScript (openclaw/src/pricing.ts utcDay),
# never datetime.fromisoformat, whose accepted forms differ between 3.9/3.10 and 3.11+.
_STAMP = re.compile(r"(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2})(?::(\d{2})(?::(\d{2})(?:[.,]\d+)?)?)?"
                    r"(?:([Zz])|([+-])(\d{2}):?(\d{2}))?")


def _calendar_day(text):
    """date of a YYYY-MM-DD prefix that names a real calendar day, else None."""
    day = text[:10]
    if not _DAY.fullmatch(day):
        return None
    try:
        return date(int(day[:4]), int(day[5:7]), int(day[8:10]))
    except ValueError:
        return None


def _stamp(value):
    """Aware datetime of a date-and-time string, UTC without an offset; None when invalid."""
    m = _STAMP.fullmatch(value)
    if not m or _calendar_day(value) is None:
        return None
    hour, minute, second = int(m.group(4)), int(m.group(5) or 0), int(m.group(6) or 0)
    off_h, off_m = int(m.group(9) or 0), int(m.group(10) or 0)
    if hour > 23 or minute > 59 or second > 59 or off_h > 23 or off_m > 59:
        return None
    offset = (off_h * 60 + off_m) * (-1 if m.group(8) == "-" else 1)
    return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), hour, minute, second,
                    tzinfo=timezone(timedelta(minutes=offset)))


def _bare_day(value):
    """Day of a string with no offset: a bare day, or one followed by a valid clock."""
    day = _calendar_day(value)
    return day.isoformat() if day and (len(value) == 10 or _stamp(value)) else None


def day_of(value):
    """Local YYYY-MM-DD of a stored moment, or None when it names no day."""
    try:
        if isinstance(value, str):
            if len(value) > 10 and _OFFSET.search(value[10:]):
                value = _stamp(value)
            else:
                return _bare_day(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d") if math.isfinite(value) and value > 0 else None
        if isinstance(value, datetime):
            value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return value.astimezone().strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def utc_day(value):
    """UTC YYYY-MM-DD of a request stamp, the day a provider bills it on.

    A bare day, or a stamp with no offset, is already UTC. None names no day."""
    try:
        if isinstance(value, str):
            if len(value) > 10 and _OFFSET.search(value[10:]):
                value = _stamp(value)
            else:
                return _bare_day(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            ok = math.isfinite(value) and value > 0
            return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d") if ok else None
        if isinstance(value, datetime):
            return (value.astimezone(timezone.utc) if value.tzinfo else value).strftime("%Y-%m-%d")
        if isinstance(value, date):
            return value.isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def request_basis(facade, parts, when):
    """UNKNOWN_DAY_BASIS when a request on a dated model names no billing day."""
    dated = any(steps(facade, model) for model, _buckets in parts or ())
    return UNKNOWN_DAY_BASIS if dated and utc_day(when) is None else None


_EARLIEST = "0001-01-01"


def _now_day():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def span_cost(facade, models, first, last, price):
    """(usd, basis) for usage known only to fall between two stamps.

    `price(as_of)` prices all of it on one day. No dated model: price(first), as
    always. A span whose UTC days share one card: that card. A span across a
    step: the cheaper card, with the range in basis. One unusable stamp: the span
    is open on that side, as far as now or the first card. No usable stamp: the
    cheaper card overall, with UNKNOWN_DAY_BASIS."""
    dated = [s for model in models for s in steps(facade, model)]
    if not dated:
        return price(first), None
    a, b = utc_day(first), utc_day(last)
    if a is None and b is None:
        days = sorted({d for model in models if steps(facade, model) for d in _days(steps(facade, model))})
        return min(price(d) for d in days), UNKNOWN_DAY_BASIS
    # A missing end stays unknown: the usage may reach to now, or back past every step.
    where = (f"up to {b} UTC, start unknown," if a is None else
             f"from {a} UTC, end unknown," if b is None else f"between {min(a, b)} and {max(a, b)} UTC")
    a, b = a or _EARLIEST, b or max(a, _now_day())
    a, b = min(a, b), max(a, b)
    costs = [price(d) for d in [a] + sorted({s["before"] for s in dated if a < s["before"] <= b})]
    low, high = min(costs), max(costs)
    if high - low < 1e-9:
        return costs[0], None
    return low, (f"usage {where} spans a price step: priced at the cheaper card, "
                 f"{low:.4f} USD; up to {high:.4f} USD at the dearer one")


def today(facade):
    """Day of the pricing clock: for a price quoted now or a row being logged now."""
    return str(facade._pricing_as_of())[:10]


def ledger_day(row):
    """Local day of a counted_reread row. Marker rows ('mk') store UTC-naive times."""
    value = row.get("event_ts")
    if row.get("source") == "mk" and isinstance(value, str) and len(value) > 10 and not _OFFSET.search(value[10:]):
        value += "Z"
    return day_of(value)


def steps(facade, model):
    """The dated steps of this model's card, () for every other model."""
    table = getattr(facade, "DATED_PRICES", None)
    if not table or not model:
        return ()
    key = facade._normalize_openai_model_name(model) or facade._normalize_gemini_model_name(model)
    return table.get(key, ()) if key else ()


def _current_day(dated):
    return max(step["before"] for step in dated)


def _days(dated):
    """One day inside every period of the card, oldest first."""
    before = [(datetime.strptime(s["before"], "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d") for s in dated]
    return before + [_current_day(dated)]


def periods(facade, key, long=False):
    """[{"before", "card"}] of a table key, oldest first; `long` takes the long-prompt cards."""
    found = (getattr(facade, "DATED_PRICES", None) or {}).get(key, ())
    if not long:
        return found
    return [{"before": s["before"], "card": s["long_context"]} for s in found if s.get("long_context")]


def card_on(facade, key, rates, when, long=False):
    """`rates` is table[key]; a dated key gets the card in force on that day."""
    dated = periods(facade, key, long)
    if not dated:
        return rates
    day = day_of(when)
    if day is None:
        return floor_card([s["card"] for s in dated] + [rates])
    return next((s["card"] for s in dated if day < s["before"]), rates)


_PROMPT_RATES = ("input", "cache_read", "cache_write", "cache_write_1h")


def cheapest(cards, cost):
    """The card on which this request's own token mix costs least; the first on a tie."""
    best = None
    for card in cards:
        value = cost(card)
        if best is None or value < best[0]:
            best = (value, card)
    return best[1]


def floor_card(cards):
    """A card for a day that is unknown when the token mix is unknown too.

    Every rate is at most that rate on every card, and every gap between two rates
    (input over cache read, say) is at most that gap on every card, so neither a
    saving priced at one rate nor one priced at a difference of two rates can come
    out larger than under any of the cards. A card at or below every other card
    on every rate and every gap is returned as is (a price step that moves every
    rate by the same factor); otherwise the per-rate minimum is scaled down until
    every gap holds. Gaps are taken between the classes one prompt token can be billed
    at (fresh input, cache read, cache write): output is never a substitute for one."""
    cards = [c for c in cards if c]
    if len(cards) == 1:
        return cards[0]
    # Only rates every card names: a missing rate has its caller's own fallback.
    fields = sorted(set(cards[0]).intersection(*cards[1:]))
    low = {f: min(c[f] for c in cards) for f in fields}
    scale = 1.0
    prompt = [f for f in fields if f in _PROMPT_RATES]
    for f in prompt:
        for g in prompt:
            gap = low[f] - low[g]
            if gap > 0:
                bound = min(c[f] - c[g] for c in cards)
                scale = min(scale, max(0.0, bound) / gap)
    for card in cards:
        if all(card[f] == low[f] for f in fields) and scale == 1.0:
            return card
    return {f: low[f] * scale for f in fields}


def pricing_day(facade, model, when):
    """`as_of` for _get_model_cost: the day, else UNDATED, on which _get_model_cost
    takes the card that is cheapest for that call's own token mix.

    None for an undated model, so its path (clock and all) is untouched."""
    dated = steps(facade, model)
    if not dated:
        return None
    return day_of(when) or UNDATED


def unknown_day(facade, model, when):
    """True when this price had to fall back to the cheaper card."""
    return bool(steps(facade, model)) and day_of(when) is None


class Rate(float):
    """The cheaper rate as a number, plus the rate in force on a given day."""
    by_day = ()

    def on(self, when):
        day = day_of(when)
        if day is None:
            return float(self)
        return next((rate for before, rate in self.by_day if before is None or day < before), float(self))


def rate(facade, model, at):
    """at(as_of) for an undated model, else a Rate over the model's periods."""
    dated = steps(facade, model)
    if not dated:
        return at(None)
    rates = [at(day) for day in _days(dated)]
    out = Rate(min(rates))
    out.by_day = tuple(zip([s["before"] for s in dated] + [None], rates))
    return out


def has_dated(terms):
    return any(isinstance(value, Rate) for _share, value in terms or ())


def blended(terms, when):
    """Sum of share * rate on that day."""
    return sum(share * (value.on(when) if isinstance(value, Rate) else value) for share, value in terms)


def grouped_usd(facade, conn, table, cutoff, rows, session_rates, bucket_day=False):
    """Dollars of compression groups whose price depends on the day.

    `rows` are (bucket, feature, model, session_uuid, session_id). Only groups on
    a dated model are split by day, so every other group keeps its one rounding.
    Returns {row: usd}, plus {"unknown": features} when a row named no day."""
    out = {}
    for row in rows:
        bucket, feature, model, uuid, sid = row
        known = facade._compression_known_model(model)
        terms = () if known else session_rates.get(uuid if uuid in session_rates else ("session_id", sid), ())
        if not (steps(facade, model) if known else has_dated(terms)):
            continue
        # The whole stamp, so the day is cut by day_of and not by SQL: a UTC stamp near
        # local midnight belongs to the local day.
        sql = ("SELECT timestamp, SUM(COALESCE(original_tokens, 0) - COALESCE(compressed_tokens, 0)) "
               f"FROM {table} WHERE timestamp >= ? AND feature IS ? AND model IS ? AND session_uuid IS ? "
               "AND session_id IS ? AND (tier IS NULL OR tier = 'measured') ")
        params = [cutoff, feature, model, uuid, sid]
        if bucket_day:
            sql += "AND substr(timestamp, 1, 10) IS ? "
            params.append(bucket)
        usd = 0.0
        for stamp, tokens in conn.execute(sql + "GROUP BY 1", params).fetchall():
            price = (facade._get_model_cost(model, 1, 0, as_of=pricing_day(facade, model, stamp)) * 1_000_000
                     if known else blended(terms, stamp))
            if day_of(stamp) is None:
                out.setdefault("unknown", set()).add(feature)
            usd += (tokens or 0) * price / 1_000_000
        out[row] = usd
    return out


def split_days(facade, conn, rows, by_day_sql, params):
    """Window-reprice rows, with groups on a dated model split by event time.

    Column 0 of a split row is the whole stamp, which the caller cuts for a bucket.

    Every other group stays exactly as summed, so its figure cannot move."""
    def dated(row):
        mix = facade._session_mix_class_terms("fresh_input", row[4], row[5])
        return bool(mix) and has_dated(mix[0])
    if not any(dated(row) for row in rows):
        return rows
    by_stamp = by_day_sql.replace("substr(e.timestamp, 1, 10)", "e.timestamp")
    return [row for row in rows if not dated(row)] + [row for row in conn.execute(by_stamp, params) if dated(row)]
