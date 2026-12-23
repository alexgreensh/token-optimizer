"""Which billed requests wrote the setup text to the cache instead of reading it.

A trimmed setup token is not paid once per request at the read price. The request that
first sends the setup text writes it, at 25 to 100 percent above the input price, and so
does a request that rebuilds the context after a pause or a compaction.

The proof uses one fact: a cache read is always the front of the prompt. So text that lies
behind the part a request read was not read by it.
  * First request of a session: the setup lists and instruction files are in the first
    message. They were written when the request left at least as many tokens unread as all
    the known parts of that message hold. What it did read then ends in front of them.
  * Any later request that read no further than that, and wrote at least that text's size,
    wrote it again.
  * Without a first-call reading only a request that read nothing at all counts.
Everything else stays at the read price: an unknown is never priced as a write.
"""
from . import run_memo

# Trim component -> the part of the first message that holds it (first_call_context.observe).
PARTS = {"agents": "agents", "skills": "skills", "claude_md": "claude_md", "memory_md": "memory_files",
         "mcp": "mcp_tools"}
# Sent only by a session that can start agents: never credited without a reading.
READING_NEEDED = ("agents",)


def limit(observation, component, tokens):
    """(read, size): a request that read no more than read and wrote at least size tokens
    wrote this component. None when the session is not shown to have sent it."""
    part = PARTS.get(component)
    if part is None or not observation:
        return None if component in READING_NEEDED else (0, int(tokens))
    parts, read = observation.get("components") or {}, observation.get("read")
    size = int(parts.get(part) or 0)
    if size <= 0:
        return None
    shown = isinstance(read, int) and observation["total"] - read >= sum(parts.values())
    return (read if shown else 0), size


def wrote(at, cr, cc):
    """Did a request that read cr and wrote cc tokens write the text at = (read, size)?"""
    return at is not None and cc > 0 and cr <= at[0] and cc >= at[1]


def price(card, tokens, cc, one_hour):
    """(1-hour dollars, 5-minute dollars) for tokens written by a request that wrote cc, one_hour of it for an hour."""
    base = float(card.get("input") or card.get("cache_read") or 0)
    five = max(base, float(card.get("cache_write") or 0))
    hour = max(base, float(card.get("cache_write_1h") or five))
    share = min(1.0, max(0.0, one_hour / cc)) if cc > 0 else 0.0
    return tokens * share * hour / 1e6, tokens * (1.0 - share) * five / 1e6


def candidates(conn, most_read):
    """owner_hash -> [(day, model, calls, cr, cc, one_hour, prompt)] of every credited request that
    wrote something and read at most most_read tokens."""
    def load():
        out = {}
        for owner, day, model, calls, cr, cc, one_hour, inp in conn.execute(
                "SELECT owner_hash, day, model, COALESCE(calls,1), COALESCE(cr,0), COALESCE(cc,0), COALESCE(cc_1h,0), "
                "COALESCE(inp,0) FROM usage_request_claims WHERE day IS NOT NULL AND COALESCE(cc,0) > 0 "
                "AND COALESCE(cr,0) <= ? AND COALESCE(calls,1) > 0", (most_read,)):
            out.setdefault(owner, []).append((day, model, int(calls), cr, cc, one_hour, cr + cc + inp))
        return out
    try:
        return run_memo.conn_memo("setup-writes", conn, (most_read,), load, latest=True)
    except Exception:
        return {}


def most_read(observations):
    """The highest read any of these sessions can prove a write with."""
    return max([0] + [o["read"] for o in observations if isinstance(o.get("read"), int)
                      and o["total"] - o["read"] >= sum((o.get("components") or {}).values())])


def of_session(observation, requests, calls, card_at):
    """{component: (requests, 1-hour dollars per token, 5-minute dollars per token)} of one main session.

    More billed requests than calls means that requests of another kind are mixed in: then
    only the first request counts, the one that read exactly what the first call read."""
    out = {}
    for component in PARTS:
        at = limit(observation, component, 0)
        found = [r for r in requests if at and wrote(at, r[3], r[4])]
        if sum(r[2] for r in requests) > calls:
            found = [r for r in found if r[3] == observation.get("read")][:1]
        n, hour, five = 0, 0.0, 0.0
        for day, model, times, _cr, cc, one_hour, prompt in found:
            card = card_at(model, prompt, day)
            if card is None or n + times > calls:
                continue
            h, f = price(card, 1, cc, one_hour)
            n, hour, five = n + times, hour + h * times, five + f * times
        if n:
            out[component] = (n, hour, five)
    return out
