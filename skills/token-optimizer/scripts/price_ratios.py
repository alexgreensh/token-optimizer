"""What a model's cache reads, cache writes and output cost, as multiples of its input price.

For modules that run without the measure facade. The numbers come from the model's own card in
pricing/prices.json: reads are 0.1x on some models, 0.05x or 0.025x on others.
Code that has the facade uses `_measure.limit_units.model_card_ratios`; a test keeps both equal.
"""
from __future__ import annotations

from typing import Any, NamedTuple, Optional


class Ratios(NamedTuple):
    read: float
    write_5m: float
    write_1h: float
    output: float


# Only for a model without a card (a synthetic or future family), or an unreadable price file.
STANDARD = Ratios(0.1, 1.25, 2.0, 5.0)


def card(model: Any, context_tokens: int = 0) -> Optional[dict]:
    """The model's Claude card in dollars per million tokens, or None.

    `context_tokens` is the whole prompt: some models have a dearer card above a limit."""
    if not isinstance(model, str) or not model:
        return None
    import re
    from task_boundary_guard import _load_prices, _resolve_model_card
    old_style = re.search(r"claude-(\d)(?:[-.](\d))?-(opus|sonnet|haiku)(?![a-z])", model.lower())
    if old_style:                                               # claude-3-5-haiku-20241022
        major, minor, family = old_style.groups()
        table = _load_prices().get("anthropic") or {}
        found = (table.get("{}_{}_{}".format(family, major, minor)) or table.get("{}_{}".format(family, major))
                 or table.get(family + "_legacy") or table.get(family))
    else:
        found = _resolve_model_card(model, context_tokens)
    return found if found and float(found.get("input") or 0) > 0 else None


def ratios(model: Any, context_tokens: int = 0) -> Ratios:
    found = card(model, context_tokens)
    if not found:
        return STANDARD
    price = float(found["input"])
    return Ratios(*(float(found[field]) / price if field in found else standard for field, standard in
                    zip(("cache_read", "cache_write", "cache_write_1h", "output"), STANDARD)))


class Prices(NamedTuple):
    fresh: float
    read: float
    write_5m: float
    write_1h: float
    output: float


def prices(model: Any, context_tokens: int = 0) -> Prices:
    """Dollars per million tokens. Sums over several models need this, ratios only compare within one.

    A model without a card counts at Sonnet's input price."""
    fresh = float((card(model, context_tokens) or card("sonnet") or {"input": 2.0})["input"])
    return Prices(fresh, *(fresh * ratio for ratio in ratios(model, context_tokens)))
