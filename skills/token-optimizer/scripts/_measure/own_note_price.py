"""Price Token Optimizer's own notes the way removed context is priced.

A note is billed twice over: as new context on the request that first sees it, and
again on every later request until the next compaction. Which rate each of those
paid is on the request itself: its model, and what it wrote to or read from the
prompt cache. The scan keeps tokens per day, model and rate, never dollars, so a
corrected price card does not need the transcripts again.

The rules are the ledger's own (_counted_oneshot_rate, is_cache_miss_turn): a first
read costs the cache write it was part of, a rebuilt cache costs that write again,
any other repeat costs a cache read.
"""
import json

from . import counted_pricing_v5

# Haiku 5.5 bills longer prompts on their own card (measure.ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD;
# the scan also runs in worker processes that have no facade).
LONG_PROMPT = 100_000
_RATES = 4  # tokens at the input rate, the 5-minute write, the 1-hour write, the cache read


def _request(line):
    """(model or '', full prompt or None, (written, 1h, 5m, read) or None) of one assistant line."""
    try:
        message = json.loads(line).get('message') or {}
        usage = message.get('usage')
        model = message.get('model')
    except (ValueError, AttributeError, RecursionError):
        return '', None, None
    model = model if isinstance(model, str) and not model.startswith('<') else ''
    if not isinstance(usage, dict) or 'input_tokens' not in usage:
        return model, None, None
    nested = usage.get('cache_creation') if isinstance(usage.get('cache_creation'), dict) else {}
    fresh, read, flat, hour, five = parts = [
        usage.get('input_tokens'), usage.get('cache_read_input_tokens', 0), usage.get('cache_creation_input_tokens', 0),
        nested.get('ephemeral_1h_input_tokens') or usage.get('ephemeral_1h_input_tokens', 0),
        nested.get('ephemeral_5m_input_tokens') or usage.get('ephemeral_5m_input_tokens', 0)]
    if not all(isinstance(value, int) and value >= 0 for value in parts):
        return model, None, None
    written = max(flat, hour + five)
    return model, fresh + read + written, (written, hour, five, read)


class Meter:
    """The notes a transcript carries right now, and what they were billed as."""

    def __init__(self):
        self.notes = []   # [tokens, is a fetch-back call, prompt size at its first read, not read yet]
        self.billed = {}  # {day: {model: tokens per rate, all notes then fetch-back calls}}

    def add(self, tokens, expand=False):
        self.notes.append([tokens, expand, None, True])

    def compacted(self):
        self.notes = []

    def request(self, day, line):
        model, prompt, cache = _request(line)
        key = model + (' long' if model and prompt is not None and prompt > LONG_PROMPT else '')
        row = self.billed.setdefault(day, {}).setdefault(key, [0] * (2 * _RATES))
        for note in self.notes:
            tokens, expand, at, new = note
            if new:
                note[2:] = prompt, False
            if new or counted_pricing_v5.is_cache_miss_turn(cache, tokens, prompt, at):
                hour = round(tokens * min(1.0, cache[1] / cache[0])) if cache and cache[0] else 0
                split = [0, tokens - hour, hour, 0] if cache and cache[0] else [tokens, 0, 0, 0]
            else:
                split = [0, 0, 0, tokens]
            for i, count in enumerate(split):
                row[i] += count
                if expand:
                    row[_RATES + i] += count


def cost(billed, start_day, end_day, card, write_rate):
    """Dollars of the days asked for: {'usd', 'expand_usd', and tokens without a price card}.

    ``card(model, prompt, day)`` is the exact price card, ``write_rate(card, cache class)``
    the ledger's rate for a first read.
    """
    out = {'usd': 0.0, 'expand_usd': 0.0, 'first': 0, 'reread': 0, 'expand_first': 0, 'expand_reread': 0}
    for day, models in billed.items():
        if not start_day <= day <= end_day:
            continue
        for key, row in models.items():
            model, _, long_prompt = key.partition(' ')
            rates = card(model, LONG_PROMPT + bool(long_prompt), day) if model else None
            for prefix, part in (('', row[:_RATES]), ('expand_', row[_RATES:])):
                fresh, five, hour, read = part
                if not rates:
                    out[prefix + 'first'] += fresh + five + hour
                    out[prefix + 'reread'] += read
                    continue
                written = write_rate(rates, (five + hour, hour, five, 0))[0] if five + hour else 0
                out[prefix + 'usd'] += (fresh * rates['input'] + (five + hour) * written
                                        + read * rates['cache_read']) / 1e6
    return out
