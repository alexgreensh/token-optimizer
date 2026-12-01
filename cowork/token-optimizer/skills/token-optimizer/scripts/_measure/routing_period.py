"""Find the four consecutive months that drove a routing estimate.

`shares` is the baseline family mix the estimate was priced against
(e.g. {"opus": 0.7, "sonnet": 0.3}); without it there is no period."""
import json
from collections import defaultdict

from . import own_price_card


def strongest(conn, facade, expected, start_date=None, shares=None):
    shares = {k: float(v) for k, v in (shares or {}).items() if v}
    if expected <= 0 or not shares or abs(sum(shares.values()) - 1.0) > 0.01:
        return None
    families = ('opus', 'sonnet', 'sonnet_legacy', 'haiku')
    rates = {fam: facade._routing_class_rates(facade._routing_reference_model(fam)) for fam in families}
    if not all(rates.values()) or any(k not in rates for k in shares):
        return None
    months = defaultdict(float)
    for (raw,) in conn.execute('SELECT daily_usage_json FROM ' + own_price_card.own_table(facade, conn, 'session_log')):
        try:
            daily = json.loads(raw or '{}')
        except (ValueError, TypeError):
            continue
        if not isinstance(daily, dict):
            continue
        for day, models in daily.items():
            if not isinstance(day, str) or len(day) != 10 or (start_date and day < start_date) or not isinstance(models, dict):
                continue
            for model, parts in models.items():
                family = facade._normalize_model_name(model)
                if family not in families or not isinstance(parts, dict) or facade._routing_class_rates(model) is None:
                    continue
                tokens = {}
                facade._add_routing_buckets(tokens, parts)
                months[day[:7]] += sum(tokens.get(k, 0) * (sum(w * rates[f][k] for f, w in shares.items()) - rates[family][k]) for k in facade._ROUTING_CLASSES) / 1e6
    total = sum(months.values())
    if total <= 0 or abs(total - expected) > max(0.02 * expected, 1.0):
        return None
    keys = sorted(months)
    choices = []
    for i in range(len(keys) - 3):
        span = keys[i:i+4]
        serial = [int(x[:4]) * 12 + int(x[5:]) for x in span]
        if all(serial[n] == serial[0] + n for n in range(4)):
            choices.append((sum(months[x] for x in span), span[0], span[-1]))
    if not choices:
        return None
    amount, start, end = max(choices)
    return {'start': start, 'end': end} if amount > total * .5 else None
