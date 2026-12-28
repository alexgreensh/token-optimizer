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


def front(transcript, estimate):
    """(read, room) of a session's first request: how far its cache read reached, and how many tokens
    are left unread beyond every known part of its first message. (0, 0) when nothing shows that."""
    from . import first_call_context, setup_step
    seen = setup_step.observe_step(first_call_context.transcript(transcript), estimate) or {}
    read = seen.get("read")
    room = seen["total"] - read - sum((seen.get("components") or {}).values()) if isinstance(read, int) else -1
    return (read, room) if room >= 0 else (0, 0)


def stands(size, index, previous, first, compacted=False):
    """How far a read may reach without touching a text of this size that request index is the first to
    carry. In the first message, and after a compaction: behind what the first request read, if that is
    shown. Added later: behind the whole prompt before it."""
    if index and not compacted:
        return previous
    return first[0] if first[1] >= size else 0


def rewritten(pieces, cr, cc):
    """Tokens of the pieces (at, size sent, tokens) that a request which read cr and wrote cc wrote."""
    found = [p for p in pieces if wrote(p[:2], cr, cc)]
    return sum(p[2] for p in found) if sum(p[1] for p in found) <= cc else 0.0


def price(card, tokens, cc, one_hour):
    """(1-hour dollars, 5-minute dollars) for tokens written by a request that wrote cc, one_hour of it for an hour."""
    base = float(card.get("input") or card.get("cache_read") or 0)
    five = max(base, float(card.get("cache_write") or 0))
    hour = max(base, float(card.get("cache_write_1h") or five))
    share = min(1.0, max(0.0, one_hour / cc)) if cc > 0 else 0.0
    return tokens * share * hour / 1e6, tokens * (1.0 - share) * five / 1e6


def reads(owners):
    """{owner hash: read} of the sessions whose first request is shown to have written the first message."""
    return {k: o["read"] for k, o in owners.items() if isinstance(o.get("read"), int)
            and o["total"] - o["read"] >= sum((o.get("components") or {}).values())}


def candidates(conn, owners):
    """owner_hash -> [(day, model, calls, cr, cc, one_hour, prompt)] of every credited request that can
    have written setup text: it wrote something, and read nothing or no more than its session's first request."""
    limits = reads(owners)
    most = max(limits.values(), default=0)

    def load():
        out = {}
        for owner, day, model, calls, cr, cc, one_hour, inp in conn.execute(
                "SELECT owner_hash, day, model, COALESCE(calls,1), COALESCE(cr,0), COALESCE(cc,0), COALESCE(cc_1h,0), "
                "COALESCE(inp,0) FROM usage_request_claims WHERE day IS NOT NULL AND COALESCE(cc,0) > 0 "
                "AND COALESCE(cr,0) <= ? AND COALESCE(calls,1) > 0", (most,)):
            if cr <= limits.get(owner, 0):
                out.setdefault(owner, []).append((day, model, int(calls), cr, cc, one_hour, cr + cc + inp))
        return out
    try:
        return run_memo.conn_memo("setup-writes", conn, hash(frozenset(limits.items())), load, latest=True)
    except Exception:
        return {}


def billed(conn, owners):
    """owner_hash -> credited requests, for these owners."""
    try:
        return {o: int(n or 0) for o, n in conn.execute(
            "SELECT owner_hash, SUM(COALESCE(calls,1)) FROM usage_request_claims GROUP BY owner_hash") if o in owners}
    except Exception:
        return {}


def of_session(observation, requests, calls, total, card_at):
    """{component: (requests, 1-hour dollars per token, 5-minute dollars per token)} of one main session.

    total credited requests can be more than the session's own calls: then others are mixed in, and
    nothing says which. At most total - calls of the writes are theirs, so that many are left out, the
    dearest first. What stays is the least this session wrote."""
    out = {}
    for component in PARTS:
        at = limit(observation, component, 0)
        found = []
        for day, model, times, cr, cc, one_hour, prompt in requests if at else ():
            card = card_at(model, prompt, day) if wrote(at, cr, cc) else None
            if card is not None:
                found += [price(card, 1, cc, one_hour)] * times
        found = sorted(found, key=sum)[:max(0, len(found) - max(0, total - calls))][:calls]
        if found:
            out[component] = (len(found), sum(h for h, _ in found), sum(f for _, f in found))
    return out


def _number(version):
    try:
        return tuple(int(x) for x in str(version).split("."))
    except ValueError:
        return None


def never_sent(observations):
    """Mark each session that shows it was started without an agent list: absent = ("agents",).

    Claude Code notes the list in the transcript when it sends one; versions before it did so keep it
    in a tool text that is not on record. So a missing note proves something only from the oldest
    version on that is seen to write it. Built-in agents are always listed: no list, no agent tool.
    Only the notes before the first request are looked at. The few main sessions that get the list after
    it lose their credit here: too little, never too much. Subagents get theirs that way and are not
    part of this step at all."""
    noted = [_number(o.get("version")) for o in observations if "agents" in (o.get("components") or {})]
    oldest = min((v for v in noted if v), default=None)
    for o in observations:
        version = _number(o.get("version"))
        if oldest and version and version >= oldest and "agents" not in (o.get("components") or {}):
            o["absent"] = ("agents",)


def built_in_only(observations, since):
    """Mark each session since then that lists only the agents Claude Code brings along: it was started
    without the user's own ones and never carried a trimmed one. Says nothing while no session since the
    trim lists an own agent: then the user may have trimmed the last one, and the short list is the saving."""
    late = [o for o in observations if since is not None and o["ts_epoch"] >= since]
    if any(o.get("own_agents") for o in late):
        for o in late:
            if o.get("own_agents") is False:
                o["absent"] = ("agents",)
