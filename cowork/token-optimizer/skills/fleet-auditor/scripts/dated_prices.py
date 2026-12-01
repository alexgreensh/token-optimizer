"""List prices that step on a date (prices.json "dated"), read at the usage day."""
from __future__ import annotations

import functools
import json
import os
from datetime import datetime, timezone


@functools.lru_cache(maxsize=4)
def load(path) -> dict:
    """model -> [(before_day, per-token card), ...] oldest first; {} when unreadable."""
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return {}
        doc = json.loads(path.read_text(encoding="utf-8"))
        return {key: sorted(((s["before"], {f: float(v) / 1e6 for f, v in s["card"].items()}) for s in steps),
                            key=lambda step: step[0])
                for key, steps in doc.get("dated", {}).items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def card_for(path, model: str, as_of=None):
    """The pre-step card when the usage day (or the pricing clock) is before the step."""
    steps = load(path).get(model, ())
    day = str(as_of or os.environ.get("TOKEN_OPTIMIZER_PRICING_AS_OF") or datetime.now(timezone.utc))[:10]
    return next((card for before, card in steps if day < before), None)
