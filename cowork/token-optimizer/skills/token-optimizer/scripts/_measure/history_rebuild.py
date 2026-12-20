"""Stage complete session scans before taking the trends database writer lock."""
import json
import sqlite3
import tempfile

from . import transcript_stream


def begin(conn, version):
    """Reject a stale scan if another collector published while we were reading."""
    conn.execute("BEGIN IMMEDIATE")
    if conn.execute("PRAGMA data_version").fetchone() != version:
        conn.rollback()
        return False
    return True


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
            "skills_json, daily_usage_json FROM session_log WHERE jsonl_path=?", (key,)).fetchone()
        if existing:
            stored_platform, partial, inp, out, messages, calls, stored_skills, daily = existing
            if stored_platform and stored_platform != platform:
                continue
            if parsed.get("incomplete") and not partial:
                continue
            # A failed secondary read can still yield a valid-looking summary.
            # Never exchange real counters for a tally or context-only estimate.
            if (inp or out) and (not (parsed["total_input_tokens"] or parsed["total_output_tokens"])
                                 or parsed.get("token_source") in ("cursor_tally_only", "grok_signals_only")):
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


def owns_transcript(conn, platform, runtime, path, uuid):
    """An adapter mismatch or cross-runtime UUID collision is ambiguous coverage."""
    if platform != runtime or runtime not in ("claude", "codex"):
        return False
    return not conn.execute(
        "SELECT 1 FROM session_log WHERE (jsonl_path=? OR session_uuid=?) "
        "AND platform IS NOT NULL AND platform<>? LIMIT 1",
        (str(path), uuid, runtime)).fetchone()


def scan(m, filepath, rebuild):
    """Gather transcript evidence without a write transaction or parser-cache mutations."""
    started = m.datetime.now().isoformat()
    parsed = m.copy.deepcopy(m._parse_session_jsonl(filepath))
    if not parsed or (rebuild and (parsed.get("incomplete") or transcript_stream.needs_resume(filepath))):
        return None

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
    for sub_jf in subagent_files:
        sub_parsed = m._parse_session_jsonl(sub_jf)
        if not sub_parsed:
            if rebuild:
                return None
            continue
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

    merged = m._session_merged_requests(filepath, parsed, subagent_files)
    copies = m._session_copy_files(filepath) if rebuild else ()
    if rebuild and any(transcript_stream.needs_resume(p) for p in [*copies, *subagent_files]):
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
            evidence = scan(m, filepath, True)
            if evidence is not None:
                spool.write(json.dumps([index, evidence], separators=(",", ":")).encode("utf-8") + b"\n")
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
        index, evidence = json.loads(line)
        yield (*files[index], evidence)
