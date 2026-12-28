"""Stage complete session scans before taking the trends database writer lock."""
import json
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from . import transcript_stream, report_work


def begin(conn, version):
    """Reject a stale scan if another collector published while we were reading."""
    conn.execute("BEGIN IMMEDIATE")
    if conn.execute("PRAGMA data_version").fetchone() != version:
        conn.rollback()
        return False
    return True


def protect_measurements(platform, parsed, stored):
    """Missing counters cannot invalidate measurements. Explicit zero charges can."""
    inp, out, cost, source, credits = stored
    if (inp or out) and ((platform in ("cursor", "copilot") and parsed.get("estimated"))
                         or parsed.get("token_source") in ("cursor_tally_only", "cursor_transcript_estimate",
                                                          "grok_signals_only")
                         or not (parsed["total_input_tokens"] or parsed["total_output_tokens"])):
        return None
    if (platform == "copilot" and parsed.get("cost_source") in (None, "copilot_no_cost_data")
            and (cost or credits is not None or source in ("copilot_premium_requests", "copilot_nano_aiu"))):
        return dict(parsed, cost_usd=cost, cost_source=source, credits=credits)
    return parsed


def adapter_update(conn, key, platform, parsed):
    """Protect the same measurements when an ordinary scan finalizes a session."""
    row = conn.execute("SELECT incomplete,input_tokens,output_tokens,cost_usd,cost_source,credits "
                       "FROM session_log WHERE jsonl_path=?", (key,)).fetchone()
    if row is None:
        return None, parsed
    return row[0] or 0, protect_measurements(platform, parsed, row[1:])


def apply_adapter(m, conn, platform, staged, version, cutoff=None, refresh_skills=None):
    """Refresh exact keys in place. The caller commits with the aggregates."""
    candidates = {}
    for key, parsed, *skills in staged:
        if not key.startswith(platform + ":") or not parsed.get("slug"):
            continue
        active = m._adapter_activity_ts(parsed)
        if cutoff is not None and active and active.timestamp() < cutoff:
            continue
        if key in candidates and parsed.get("incomplete"):
            continue
        candidates[key] = (parsed, skills)
    if not candidates or not begin(conn, version):
        return 0

    count = 0
    for key, (parsed, skills) in candidates.items():
        existing = conn.execute(
            "SELECT platform, incomplete, input_tokens, output_tokens, message_count, api_calls, "
            "skills_json, daily_usage_json, cost_usd, cost_source, credits "
            "FROM session_log WHERE jsonl_path=?", (key,)).fetchone()
        if existing:
            stored_platform, partial, inp, out, messages, calls, stored_skills, daily, *billing = existing
            if stored_platform and stored_platform != platform:
                continue
            if parsed.get("incomplete") and not partial:
                continue
            # A failed secondary read can still yield a valid-looking summary.
            # Never exchange real counters for a tally or context-only estimate.
            parsed = protect_measurements(platform, parsed, (inp, out, *billing))
            if parsed is None:
                continue
            if daily and parsed.get("daily_usage") is None:
                first = m._request_local_day(parsed.get("first_ts"))
                last = m._request_local_day(parsed.get("last_ts"))
                if not first or first != last:
                    continue
            if platform == "hermes":
                # A live snapshot can lag a rollup. Skills may exist only in the rollup.
                counters = (parsed["total_input_tokens"], parsed["total_output_tokens"],
                            parsed["message_count"], parsed.get("api_calls", 0))
                if any(new < (old or 0) for new, old in zip(counters, (inp, out, messages, calls))):
                    continue
                parsed = dict(parsed, skills_used=m._safe_json_dict(stored_skills))
        if not m._insert_normalized_session(conn, key, parsed, platform, platform, quiet=True, rebuild=True):
            raise sqlite3.IntegrityError("session rebuild failed to write a validated row")
        if refresh_skills:
            refresh_skills(conn, key, *skills)
        count += 1
    return count


def owns_transcript(conn, platform, runtime, path):
    """Different runtimes may use the same UUID, but cannot share a path."""
    if platform != runtime or runtime not in ("claude", "codex"):
        return False
    return not conn.execute(
        "SELECT 1 FROM session_log WHERE jsonl_path=? "
        "AND platform IS NOT NULL AND platform<>? LIMIT 1",
        (str(path), runtime)).fetchone()


def current_owners(m, conn, version, owners):
    """Read owners and claims in the same SQLite snapshot as the session write.

    A deferred transaction takes no writer lock during parsing. If a writer
    commits after the first read, SQLite refuses a stale snapshot's write.
    Reuse the owner set across batches only when no other connection committed.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN")
    current = conn.execute("PRAGMA data_version").fetchone()
    if owners is None or current != version:
        owners = m._live_usage_owners(conn, strict=True)
    return current, owners


def _extra_usage(m, merged, own):
    """Return just the growth in this owner's shares, including streamed replies."""
    extra = {}
    for key, usage in merged.items():
        base = m._request_base_key(key)
        if base is None:  # rotated shares and positional records lack a new claim
            continue
        prior = own.get(base, {})
        entry = dict(usage)
        for field in m._SHARE_FIELDS:
            entry[field] = max(0, int(usage.get(field) or 0) - int(prior.get(field) or 0))
        entry["n"] = int(not usage.get("advisor") and usage.get("n", 1) and not prior.get("n"))
        if not m._net_request_is_empty(entry):
            extra[key] = entry
    return extra


def merge_copy(m, conn, winner, owner, merged, own, parent, parsed=None, daily_metrics=None):
    """Credit new shares and exclusive skill/tool evidence to the winner.

    A shorter copy may be the last readable file or carry exclusive skill/tool
    calls. Replacing the winner would discard its messages, while ignoring the
    losing copy's skills/tools would drop real usage evidence.
    """
    from . import usage_evidence
    delta = _extra_usage(m, merged, own)
    has_usage_extra = bool(parsed and (parsed.get("skills_used") or parsed.get("subagents_used") or parsed.get("tool_calls")))
    if not delta and not has_usage_extra:
        return False
    row = conn.execute(
        "SELECT daily_usage_json,parent_daily_usage_json,daily_calls_json,model_usage_json,"
        "all_model_usage_json,model_usage_breakdown_json,first_activity_day,last_activity_day,"
        "date,cache_hit_rate,skills_json,subagents_json,tool_calls_json,daily_metrics_json "
        "FROM session_log WHERE id=?", (winner[0],)).fetchone()
    daily, parent_daily, calls, models, all_models, breakdown = (m._safe_json_dict(v) for v in row[:6])
    win_skills, win_subagents, win_tools, win_dm = (m._safe_json_dict(v) for v in row[10:14])
    if parsed:
        holder = {
            "skills_used": win_skills,
            "subagents_used": win_subagents,
            "tool_calls": win_tools,
            "daily_metrics": win_dm,
        }
        usage_evidence.merge_parsed_usage(
            holder,
            {
                "skills_used": parsed.get("skills_used") or {},
                "subagents_used": parsed.get("subagents_used") or {},
                "tool_calls": parsed.get("tool_calls") or {},
                "daily_metrics": daily_metrics if isinstance(daily_metrics, dict) else (parsed.get("daily_metrics") or {}),
            },
        )
        win_skills, win_subagents, win_tools, win_dm = (
            holder["skills_used"], holder["subagents_used"], holder["tool_calls"], holder["daily_metrics"]
        )
    if delta:
        totals = m._parsed_with_requests({}, delta)
        direct = m._parsed_with_requests({}, {k: v for k, v in delta.items() if k in parent})
        m._merge_daily_usage(daily, totals["daily_usage"])
        m._merge_daily_usage(parent_daily, direct["daily_usage"])
        m._merge_daily_usage({"all": breakdown}, {"all": direct["model_usage_breakdown"]})
        for dest, usage in ((models, direct), (all_models, totals)):
            for model, tokens in usage["model_usage"].items():
                dest[model] = dest.get(model, 0) + tokens
        for usage in delta.values():
            if usage["n"] and usage.get("day"):
                day = usage["day"]
                calls[day] = calls.get(day, 0) + 1
        days = m._activity_bounds(daily, parent_daily, {day: {} for day in row[6:9] if day})
        old_input = winner[2] or 0
        reads = old_input * (row[9] or 0) + totals["total_cache_read"]
        updated = conn.execute(
            """UPDATE session_log SET input_tokens=COALESCE(input_tokens,0)+?,
                 output_tokens=COALESCE(output_tokens,0)+?, api_calls=COALESCE(api_calls,0)+?,
                 cache_create_1h_tokens=COALESCE(cache_create_1h_tokens,0)+?,
                 cache_create_5m_tokens=COALESCE(cache_create_5m_tokens,0)+?, cache_hit_rate=?,
                 daily_usage_json=?,parent_daily_usage_json=?,daily_calls_json=?,model_usage_json=?,
                 all_model_usage_json=?,model_usage_breakdown_json=?,first_activity_day=?,
                 last_activity_day=?,date=?,skills_json=?,subagents_json=?,tool_calls_json=?,
                 daily_metrics_json=? WHERE id=?""",
            (totals["total_input_tokens"], totals["total_output_tokens"], direct["api_calls"],
             totals["total_cache_create_1h"], totals["total_cache_create_5m"],
             reads / max(1, old_input + totals["total_input_tokens"]),
             *(json.dumps(v) for v in (daily, parent_daily, calls, models, all_models, breakdown)),
             days[0] if days else None, days[-1] if days else None, days[-1] if days else "",
             *(json.dumps(v) for v in (win_skills, win_subagents, win_tools, win_dm)),
             winner[0]))
        if updated.rowcount != 1:
            raise sqlite3.IntegrityError("copy usage did not reach its session")
        m._claim_requests(conn, owner, {k: merged[k] for k in delta}, strict=True)
        return True
    updated = conn.execute(
        """UPDATE session_log SET skills_json=?,subagents_json=?,tool_calls_json=?,
             daily_metrics_json=? WHERE id=?""",
        (*(json.dumps(v) for v in (win_skills, win_subagents, win_tools, win_dm)), winner[0]),
    )
    return updated.rowcount == 1


def merge_requests(m, per_file):
    """Merge per-request maxima across copies or delegated transcripts."""
    if not all(p is None or "request_usage" in p for _, p in per_file):
        return None
    merged = {}
    for path, p in per_file:
        for key, u in ((p or {}).get("request_usage") or {}).items():
            if str(key).startswith("__noreq__"):
                # No requestId: keyed by file name and position, so the same
                # record in two copies of one file still counts once.
                key = f"{m.Path(path).name}:{key}"
            prev = merged.get(key)
            if prev is None:
                merged[key] = dict(u)
                continue
            for field in ("inp", "out", "cr", "cc", "cc_1h", "cc_5m"):
                prev[field] = max(int(prev.get(field) or 0), int(u.get(field) or 0))
            # Same request seen twice: attributes must not depend on file order.
            # A real model beats "unknown"; the earliest dated day wins.
            days = [d for d in (prev.get("day"), u.get("day")) if d]
            prev["day"] = min(days) if days else None
            models = sorted(name for name in (prev.get("model"), u.get("model")) if name and name != "unknown")
            prev["model"] = models[0] if models else (prev.get("model") or u.get("model"))
    return merged


def scan(m, filepath, rebuild):
    """Gather transcript evidence without a write transaction or parser-cache mutations."""
    started = m.datetime.now().isoformat()
    parsed = m.copy.deepcopy(m._parse_session_jsonl(filepath))
    if not parsed or parsed.get("incomplete") or transcript_stream.needs_resume(filepath):
        return None

    copies = m._session_copy_files(filepath)
    parents = [(str(filepath), parsed)]
    for copy in copies:
        related = m._parse_session_jsonl(copy)
        if not related or related.get("incomplete"):
            return None
        parents.append((str(copy), related))
    if copies:
        from . import usage_evidence
        parent_requests = merge_requests(m, parents)
        if parent_requests is not None:
            # Copies contribute calls and pricing, but the message count is
            # the winning file's. Only remove replays from that file's replies.
            parsed["_message_keys"] = list(parsed["request_usage"])
            parsed = m._parsed_with_requests(parsed, parent_requests)
        for _, related in parents[1:]:
            usage_evidence.merge_parsed_usage(parsed, related)

    subagent_files = m._session_subagent_files(filepath)
    # Keep parsed["daily_metrics"] parent-only: _session_daily_metrics merges
    # subagent days into a copy, and mutating the memoized parse result would
    # double-count subagent metrics on any later pass over the same file.
    session_daily_metrics = m._session_daily_metrics(parsed, subagent_files)
    for sub_jf in subagent_files:
        sub_skills, sub_agents = m._extract_skills_and_agents_from_subagent(sub_jf)
        for sk, cnt in sub_skills.items():
            parsed["skills_used"][sk] = parsed["skills_used"].get(sk, 0) + cnt
        for ag, cnt in sub_agents.items():
            parsed["subagents_used"][ag] = parsed["subagents_used"].get(ag, 0) + cnt

    # Keep parent-only usage for pricing. Model attribution includes subagents.
    all_model_usage = dict(parsed["model_usage"])
    children = []
    for sub_jf in subagent_files:
        sub_parsed = m._parse_session_jsonl(sub_jf)
        if not sub_parsed or sub_parsed.get("incomplete"):
            return None
        children.append((str(sub_jf), sub_parsed))
        for tname, tcnt in (sub_parsed.get("tool_calls") or {}).items():
            if tcnt:
                parsed["tool_calls"][tname] = parsed["tool_calls"].get(tname, 0) + tcnt
        # Aggregate model_usage (for model_daily)
        if sub_parsed.get("model_usage"):
            for model_id, tokens in sub_parsed["model_usage"].items():
                if model_id.startswith("<"):  # skip synthetic IDs
                    continue
                all_model_usage[model_id] = (
                    all_model_usage.get(model_id, 0) + tokens
                )
        # v5.4.9: also roll subagent token totals up into session_log
        parsed["total_input_tokens"] = (parsed.get("total_input_tokens") or 0) + (sub_parsed.get("total_input_tokens") or 0)
        parsed["total_output_tokens"] = (parsed.get("total_output_tokens") or 0) + (sub_parsed.get("total_output_tokens") or 0)
        parsed["total_cache_create_1h"] = (parsed.get("total_cache_create_1h") or 0) + (sub_parsed.get("total_cache_create_1h") or 0)
        parsed["total_cache_create_5m"] = (parsed.get("total_cache_create_5m") or 0) + (sub_parsed.get("total_cache_create_5m") or 0)

    merged = merge_requests(m, parents + children)
    if any(transcript_stream.needs_resume(p) for p in [*copies, *subagent_files]):
        return None
    daily = None
    if merged is None:
        daily = m._session_daily_usage(filepath, parsed=parsed, subagent_files=subagent_files)
    return (started, parsed, session_daily_metrics, all_model_usage, merged, daily,
            bool(subagent_files or copies), m._session_stale_waste_tokens(filepath) if rebuild else None)


def stage_transcripts(m, files):
    """Keep memory bounded on deep rebuilds. Spill only under the private snapshot directory."""
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, dir=m.SNAPSHOT_DIR)
    try:
        for index, (filepath, _, _) in enumerate(files):
            report_work.checkpoint()
            stamp = report_work.group_stamp(m, filepath)
            evidence = scan(m, filepath, True)
            if evidence is not None:
                spool.write(json.dumps([index, evidence, stamp], separators=(",", ":")).encode("utf-8") + b"\n")
        if not spool.tell():
            spool.close()
            return None
        spool.seek(0)
        return spool
    except BaseException:
        spool.close()
        raise


def staged_transcripts(files, spool):
    for line in spool:
        index, evidence, stamp = json.loads(line)
        yield (*files[index], evidence, stamp)


def not_counted(conn, files):
    """`files` without the subagent files that a stored parent session already counts.

    Claude Code can clean up a session's transcript and leave its subagent files.
    The parent's row was read together with every subagent file there was at that
    moment, so one that has not changed since would count twice as a session of
    its own. Only leaves out files, never touches a row."""
    parents, out = {}, []
    for entry in files:
        path = Path(entry[0])
        if path.parent.name == "subagents":
            parent = str(path.parent.parent) + ".jsonl"
            if parent not in parents:
                row = conn.execute("SELECT MAX(collected_at) FROM session_log WHERE jsonl_path=? "
                                   "AND COALESCE(incomplete,0)=0", (parent,)).fetchone()
                try:
                    parents[parent] = datetime.fromisoformat(row[0]).timestamp()
                except (TypeError, ValueError):
                    parents[parent] = None
            if parents[parent] is not None and entry[1] <= parents[parent]:
                continue
        out.append(entry)
    return out
