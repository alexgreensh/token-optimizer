"""An unattributed cost-per-message trend on the same like-for-like price basis
as the transformation card: today's reference card for the model family that did
the work. Generation price movement therefore does not move the index through
price, while family routing still changes what a message costs."""
import json
import math
from collections import defaultdict

from . import like_for_like
from . import _compat


def index_rows(rows):
    monthly_cost = defaultdict(float)
    monthly_messages = defaultdict(int)
    try:
        facade = _compat.facade()
    except KeyError:
        # Unit tests import this module directly; production always resolves the
        # already-loaded measure facade. Importing here keeps the module pure for
        # callers while avoiding a circular import during measure startup.
        import measure as facade

    for day, messages, raw in rows:
        try:
            messages = int(messages or 0)
            models = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
            if not day or messages < 0 or not isinstance(models, dict):
                continue
            classes = {}
            for model, parts in models.items():
                key = like_for_like.model_key(facade, model)
                if key and isinstance(parts, dict):
                    like_for_like.add_parts(classes.setdefault(key, like_for_like.empty_classes()), parts)
            valued = like_for_like.value_model_classes(facade, classes)
            if not valued or valued["coverage"] < 0.80 or not math.isfinite(valued["usd"]):
                continue
            month = str(day)[:7]
            monthly_cost[month] += valued["usd"]
            monthly_messages[month] += messages
        except (TypeError, ValueError, OverflowError):
            continue
    values = [(month, monthly_cost[month] / monthly_messages[month])
              for month in sorted(monthly_messages)
              if monthly_messages[month] and monthly_cost[month] > 0]
    if not values:
        return []
    base = values[0][1]
    return [{'month': month, 'index': round(value / base * 100, 1),
             'price_basis': 'current_model_reference'} for month, value in values]


def query(conn):
    from session_activity import ensure_activity_view
    ensure_activity_view(conn)
    rows = conn.execute("SELECT date, message_count, model_usage_breakdown_json FROM session_activity WHERE COALESCE(is_sidechain,0)=0 ORDER BY date").fetchall()
    return index_rows(rows)
