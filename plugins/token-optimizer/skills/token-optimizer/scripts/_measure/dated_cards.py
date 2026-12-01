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
_OFFSET = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$")


def day_of(value):
    """Local YYYY-MM-DD of a stored moment, or None when it names no day."""
    try:
        if isinstance(value, str):
            if len(value) > 10 and _OFFSET.search(value[10:]):
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            else:
                day = value[:10]
                return day if _DAY.fullmatch(day) and datetime.strptime(day, "%Y-%m-%d") else None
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
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            else:
                day = value[:10]
                return day if _DAY.fullmatch(day) and datetime.strptime(day, "%Y-%m-%d") else None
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


def span_cost(facade, models, first, last, price):
    """(usd, basis) for usage known only to fall between two stamps.

    `price(as_of)` prices all of it on one day. No dated model: price(first), as
    always. A span whose UTC days share one card: that card. A span across a
    step: the cheaper card, with the range in basis. No usable stamp: the
    cheaper card overall, with UNKNOWN_DAY_BASIS."""
    dated = [s for model in models for s in steps(facade, model)]
    if not dated:
        return price(first), None
    a, b = utc_day(first) or utc_day(last), utc_day(last) or utc_day(first)
    if a is None:
        days = sorted({d for model in models if steps(facade, model) for d in _days(steps(facade, model))})
        return min(price(d) for d in days), UNKNOWN_DAY_BASIS
    a, b = min(a, b), max(a, b)
    costs = [price(d) for d in [a] + sorted({s["before"] for s in dated if a < s["before"] <= b})]
    low, high = min(costs), max(costs)
    if high - low < 1e-9:
        return costs[0], None
    return low, (f"usage between {a} and {b} UTC spans a price step: priced at the cheaper card, "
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


def card_on(facade, key, rates, when):
    """`rates` is table[key]; a dated key gets the card in force on that day."""
    dated = (getattr(facade, "DATED_PRICES", None) or {}).get(key)
    if not dated:
        return rates
    day = day_of(when)
    if day is None:
        return min([s["card"] for s in dated] + [rates], key=lambda card: card["input"])
    return next((s["card"] for s in dated if day < s["before"]), rates)


def pricing_day(facade, model, when):
    """`as_of` for _get_model_cost: the day, else a day on the cheaper card.

    None for an undated model, so its path (clock and all) is untouched."""
    dated = steps(facade, model)
    if not dated:
        return None
    return day_of(when) or min(_days(dated), key=lambda d: facade._get_model_cost(model, 1_000_000, 0, 0, 0, as_of=d))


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
