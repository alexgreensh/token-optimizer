"""Background skill-listing classifier and restore-on-use detector.

Split out of `skill_listing_policy.py` so the SessionStart hot path never
compiles classification regexes or pulls in facade/usage modules, while every
file stays well under the 1,000-line ceiling.

Uses ONLY `_measure/usage_evidence.py` and `_measure/usage_coverage.py` to
decide relevance (never legacy trackers). Python 3.9+ stdlib only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import stat
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import skill_listing_policy as _slp

# Safety / required-workflow protection patterns (fail-safe: keep complete).
_SAFETY_NAME_RE = re.compile(
    r"(?:^|[-_:])("
    r"safety|safe|security|sec|forensics|auth|oauth|cred|secret|guard|gate|"
    r"policy|compliance|audit|verify|incident|backup|restore|release|deploy|"
    r"rollback|approval|consent|privacy|redact|sandbox|protect|required|"
    r"mandatory|critical|health|doctor|uninstall|recover|checkpoint"
    r")(?:$|[-_:])",
    re.IGNORECASE,
)
_REQUIRED_DESC_RE = re.compile(
    r"(?:\b(?:must|always|required|mandatory|no exceptions|security gate|"
    r"before installing|before shipping|before pushing|before deleting|"
    r"never skip|non-negotiable|safety check|compliance|approval gate|"
    r"forensics audit|fail[- ]closed)\b)",
    re.IGNORECASE,
)
_FRONTMATTER_BOOL_PROTECT_RE = re.compile(
    r"^(?:always-full|required|mandatory|safety-critical)\s*:\s*true\b|"
    r"^user-invocable\s*:\s*false\b",
    re.IGNORECASE | re.MULTILINE,
)
_DISABLE_MODEL_INV_RE = re.compile(
    r"^disable-model-invocation\s*:\s*true\b",
    re.IGNORECASE | re.MULTILINE,
)
_FM_NAME_RE = re.compile(r"^name\s*:\s*(.+)$", re.MULTILINE)
_FM_DESC_RE = re.compile(r"^description\s*:\s*(.*)$", re.MULTILINE)

# Generic/ambiguous bare names that rely on descriptions to disambiguate intent.
_AMBIGUOUS_GENERIC_NAMES = frozenset({
    "ai", "ask", "audit", "build", "chat", "check", "clean", "code", "commit",
    "data", "debug", "deploy", "do", "docs", "edit", "file", "fix", "go",
    "help", "info", "init", "list", "merge", "notes", "ops", "os", "plan",
    "read", "review", "run", "search", "setup", "status", "sync", "task",
    "test", "update", "work", "write",
})

_BUILTIN_LOCAL_COMMANDS = frozenset({
    "clear", "compact", "help", "exit", "quit", "model", "status", "cost",
    "context", "mcp", "hooks", "memory", "config", "permissions", "login",
    "logout", "doctor", "bug", "init", "resume", "rewind", "rename", "export",
    "vim", "terminal-setup", "release-notes", "stats", "usage", "skills",
    "agents", "plugins", "plugin", "plan", "fast", "effort", "add-dir",
})


def parse_frontmatter(text: str) -> Tuple[str, Optional[str], str]:
    """Return (raw_frontmatter, declared_name, description_text)."""
    clean = text.lstrip("\ufeff")
    lines = clean.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return "", None, ""
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end_idx is None:
        return "", None, ""
    fm_lines = lines[1:end_idx]
    fm_text = "\n".join(fm_lines)

    name_val: Optional[str] = None
    m_name = _FM_NAME_RE.search(fm_text)
    if m_name:
        name_val = m_name.group(1).strip().strip("\"'")

    desc_val = ""
    for idx, line in enumerate(fm_lines):
        m_desc = _FM_DESC_RE.match(line)
        if not m_desc:
            continue
        rest = m_desc.group(1).strip()
        if rest in (">", "|", ">-", "|-", ">+", "|+"):
            collected: List[str] = []
            for sub in fm_lines[idx + 1:]:
                if sub and not sub.startswith((" ", "\t")):
                    break
                collected.append(sub.strip())
            desc_val = " ".join(c for c in collected if c)
        else:
            desc_val = rest.strip("\"'")
            extra: List[str] = []
            for sub in fm_lines[idx + 1:]:
                if sub.startswith((" ", "\t")) and sub.strip():
                    extra.append(sub.strip())
                else:
                    break
            if extra:
                desc_val = (desc_val + " " + " ".join(extra)).strip()
        break
    return fm_text, name_val, desc_val


def norm_ident(name: str) -> str:
    return re.sub(r"[^a-z0-9:]", "", str(name or "").strip().lower())


def _stem_tokens(name: str) -> Set[str]:
    bare = str(name or "").split(":")[-1].lower()
    return {t for t in re.split(r"[^a-z0-9]+", bare) if t}


def _edit_distance_le_1(a: str, b: str) -> bool:
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(1 for x, y in zip(a, b) if x != y) <= 1
    short, long_ = (a, b) if la < lb else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long_):
        if short[i] == long_[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def detect_ambiguous_names(
    names: Sequence[str],
    dir_to_name: Mapping[str, str],
    plugin_skill_names: Iterable[str],
) -> Set[str]:
    """Identify every skill name whose bare name is ambiguous without its description."""
    ambiguous: Set[str] = set()
    bare_counts: Dict[str, int] = {}
    norm_to_names: Dict[str, Set[str]] = {}
    alias_to_names: Dict[str, Set[str]] = {}
    token_sets: Dict[str, Set[str]] = {}

    all_bare_peers: Set[str] = {
        ps.split(":")[-1].lower() for ps in plugin_skill_names if isinstance(ps, str) and ps
    }
    unique_names = sorted(set(names))
    for nm in names:
        bare = nm.split(":")[-1].lower()
        bare_counts[bare] = bare_counts.get(bare, 0) + 1

    for nm in unique_names:
        bare = nm.split(":")[-1].lower()
        alias = str(dir_to_name.get(nm) or nm).strip()
        alias_bare = alias.split(":")[-1].lower()
        norm_to_names.setdefault(norm_ident(bare), set()).add(nm)
        norm_to_names.setdefault(norm_ident(alias_bare), set()).add(nm)
        alias_to_names.setdefault(alias_bare, set()).add(nm)
        token_sets[nm] = _stem_tokens(nm)

        if (
            bare_counts.get(bare, 0) > 1
            or bare in all_bare_peers
            or alias_bare in all_bare_peers
            or len(bare) < 4
            or len(alias_bare) < 4
            or bare in _AMBIGUOUS_GENERIC_NAMES
            or alias_bare in _AMBIGUOUS_GENERIC_NAMES
            or bare in _BUILTIN_LOCAL_COMMANDS
            or alias_bare in _BUILTIN_LOCAL_COMMANDS
        ):
            ambiguous.add(nm)

    for group in list(norm_to_names.values()) + list(alias_to_names.values()):
        if len(group) > 1:
            ambiguous.update(group)

    for i, a in enumerate(unique_names):
        ba, ta = a.split(":")[-1].lower(), token_sets[a]
        for b in unique_names[i + 1:]:
            bb, tb = b.split(":")[-1].lower(), token_sets[b]
            if _edit_distance_le_1(ba, bb):
                ambiguous.add(a)
                ambiguous.add(b)
            elif ta and tb and (ta == tb or (len(ta) == 1 and ta.issubset(tb)) or (len(tb) == 1 and tb.issubset(ta))):
                ambiguous.add(a)
                ambiguous.add(b)
    return ambiguous


def _skill_age_ok(skill_dir: Path, skill_md: Path, *, now: datetime, window_days: int) -> bool:
    from _measure import instruction_reach  # noqa: PLC0415
    cutoff_ts = (now - timedelta(days=window_days)).timestamp()
    try:
        st_dir = skill_dir.lstat()
        st_md = skill_md.lstat()
        if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
            return False
        if stat.S_ISLNK(st_md.st_mode) or not stat.S_ISREG(st_md.st_mode):
            return False
        return max(instruction_reach.changed_at(st_dir), instruction_reach.changed_at(st_md)) <= cutoff_ts
    except OSError:
        return False


def classify_skills(
    *,
    components: Mapping[str, Any],
    coverage: Mapping[str, Any],
    used_dirs: Set[str],
    docs: Optional[Mapping[Any, str]],
    skills_root: Path,
    runtime: str = "claude",
    settings_data: Optional[Mapping[str, Any]] = None,
    settings_paths: Sequence[Optional[Path]] = (),
    to_owned_keys: Iterable[str] = (),
    extra_used_skills: Iterable[str] = (),
    keep_complete_allowlist: Iterable[str] = (),
    own_check=None,
    safe_name_check=None,
    referenced_check=None,
    now: Optional[datetime] = None,
    window_days: int = _slp.DEFAULT_WINDOW_DAYS,
) -> Dict[str, Any]:
    """Classify every installed skill into 'on' (complete) vs 'name-only' (shortened)."""
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    skill_info = components.get("skills") if isinstance(components.get("skills"), Mapping) else {}
    plugin_info = components.get("plugin_skills") if isinstance(components.get("plugin_skills"), Mapping) else {}
    names = list(skill_info.get("names") or ())
    dir_to_name = dict(skill_info.get("dir_to_name") or {})
    plugin_names = list(plugin_info.get("names") or ())

    owned_set = {str(x).strip() for x in (to_owned_keys or ()) if isinstance(x, str) and x.strip()}
    user_overrides = _slp._read_user_skill_overrides(
        settings_paths,
        extra_settings_data=settings_data,
        ignore_to_owned_in_extra=owned_set,
    )
    allowlist = {str(x).strip() for x in (keep_complete_allowlist or ()) if isinstance(x, str) and x.strip()}
    mcp_blob = {None: json.dumps((settings_data or {}).get("mcpServers", {}))}
    ambiguous_set = detect_ambiguous_names(names, dir_to_name, plugin_names)
    combined_used = set(used_dirs) | {str(x).strip() for x in (extra_used_skills or ()) if isinstance(x, str) and x.strip()}
    used_norm = {norm_ident(u) for u in combined_used if u}

    cov_state = str(coverage.get("state") or "unknown")
    cov_complete = bool(coverage.get("complete")) and cov_state == "complete_zero" and int(coverage.get("span_days") or 0) >= window_days

    if safe_name_check is None:
        safe_name_check = lambda n: (
            isinstance(n, str) and n not in ("", ".", "..") and n.isprintable()
            and "/" not in n and "\\" not in n and Path(n).name == n
        )
    if own_check is None:
        own_check = lambda n: str(n or "").lower().split(":")[-1].startswith((
            "token-optimizer", "token-coach", "token-dashboard", "fleet-auditor", "resume-checkpoint",
        ))
    if referenced_check is None:
        def referenced_check(doc_map, nm):
            pat = r"(?<![\w-])" + re.escape(nm) + r"(?![\w-])"
            return any(re.search(pat, txt, re.I) for owner, txt in doc_map.items() if owner != nm)

    overrides: Dict[str, str] = {}
    entries: List[Dict[str, Any]] = []
    protected_skills: List[str] = []
    used_skills: List[str] = []
    ambiguous_skills: List[str] = []
    shortened_skills: List[str] = []
    tokens_before = tokens_after = chars_before = chars_after = 0

    for name in sorted(set(names)):
        alias = str(dir_to_name.get(name) or name).strip() or name
        skill_dir = Path(skills_root) / name
        skill_md = skill_dir / "SKILL.md"
        keep_reasons: List[str] = []

        if runtime != "claude":
            keep_reasons.append(f"runtime_unsupported:{runtime}")
        if not cov_complete:
            keep_reasons.append(f"coverage_incomplete:{cov_state}")
        if not safe_name_check(name):
            keep_reasons.append("unsafe_name")
        if own_check(name) or (alias != name and own_check(alias)):
            keep_reasons.append("own_tool_skill")

        if (
            name in combined_used
            or alias in combined_used
            or norm_ident(name) in used_norm
            or norm_ident(alias) in used_norm
        ):
            keep_reasons.append("used_in_window")
            used_skills.append(name)

        if name in ambiguous_set:
            keep_reasons.append("ambiguous_name")
            ambiguous_skills.append(name)
        if name in user_overrides or alias in user_overrides:
            keep_reasons.append("user_override_present")
        if name in allowlist or alias in allowlist:
            keep_reasons.append("user_allowlisted")
        if not _skill_age_ok(skill_dir, skill_md, now=now_dt, window_days=window_days):
            keep_reasons.append("under_30d_observation")

        raw_text = ""
        try:
            if not skill_md.is_symlink() and skill_md.is_file():
                raw_text = skill_md.read_text(encoding="utf-8", errors="replace")
            else:
                keep_reasons.append("unreadable_skill_md")
        except OSError:
            keep_reasons.append("unreadable_skill_md")

        fm_text, fm_name, desc_text = parse_frontmatter(raw_text)
        effective_name = fm_name or alias
        if effective_name in user_overrides and "user_override_present" not in keep_reasons:
            keep_reasons.append("user_override_present")
        if (
            effective_name in combined_used
            or norm_ident(effective_name) in used_norm
        ) and "used_in_window" not in keep_reasons:
            keep_reasons.append("used_in_window")
            used_skills.append(effective_name)
        if fm_name and fm_name != name and own_check(fm_name):
            keep_reasons.append("own_tool_skill")
        if _DISABLE_MODEL_INV_RE.search(fm_text):
            keep_reasons.append("already_hidden")
        if _FRONTMATTER_BOOL_PROTECT_RE.search(fm_text):
            keep_reasons.append("frontmatter_protected")
        if docs is None:
            keep_reasons.append("references_unchecked")
        if (
            referenced_check(docs or {}, name)
            or (effective_name != name and referenced_check(docs or {}, effective_name))
            or referenced_check(mcp_blob, name)
            or (effective_name != name and referenced_check(mcp_blob, effective_name))
        ):
            keep_reasons.append("referenced_in_instructions")
        if (
            _SAFETY_NAME_RE.search(name)
            or _SAFETY_NAME_RE.search(effective_name)
            or _REQUIRED_DESC_RE.search(desc_text)
        ):
            keep_reasons.append("safety_or_required_workflow")

        full_line = _slp._render_entry_text(effective_name, desc_text, "on")
        short_line = _slp._render_entry_text(effective_name, "", "name-only")
        full_tok = _slp.estimate_tokens_fast(full_line)
        short_tok = _slp.estimate_tokens_fast(short_line)
        saved_tok = max(0, full_tok - short_tok)
        if saved_tok < _slp.MIN_DESC_TOKENS_SAVED:
            keep_reasons.append("description_too_short")

        dedup_reasons = list(dict.fromkeys(keep_reasons))
        decision = "name-only" if not dedup_reasons else "on"

        in_listing = "already_hidden" not in dedup_reasons and user_overrides.get(effective_name) not in ("off", "user-invocable-only")
        if in_listing:
            tokens_before += full_tok
            chars_before += len(full_line) + 1
            if decision == "name-only":
                tokens_after += short_tok
                chars_after += len(short_line) + 1
            else:
                tokens_after += full_tok
                chars_after += len(full_line) + 1

        if decision == "name-only":
            overrides[effective_name] = "name-only"
            shortened_skills.append(effective_name)
        else:
            protected_skills.append(effective_name)
            if effective_name != name:
                protected_skills.append(name)

        entries.append({
            "dir_name": name,
            "skill_name": effective_name,
            "decision": decision,
            "keep_reasons": dedup_reasons,
            "full_tokens": full_tok,
            "name_only_tokens": short_tok,
            "saved_tokens": saved_tok if decision == "name-only" else 0,
        })

    return {
        "runtime": runtime,
        "coverage_state": cov_state,
        "coverage_complete": cov_complete,
        "window_days": window_days,
        "overrides": overrides,
        "shortened_skills": sorted(set(shortened_skills)),
        "protected_skills": sorted(set(protected_skills)),
        "used_skills": sorted(set(used_skills)),
        "ambiguous_skills": sorted(set(ambiguous_skills)),
        "tokens_before": tokens_before,
        "tokens_after": tokens_after,
        "tokens_saved_per_request": max(0, tokens_before - tokens_after),
        "chars_before": chars_before,
        "chars_after": chars_after,
        "skills_total": len(entries),
        "skills_shortened": len(overrides),
        "skills_kept_complete": len(entries) - len(overrides),
        "entries": entries,
    }


def detect_shortened_skill_invocations(
    records: Iterable[Mapping[str, Any]],
    shortened_skills: Iterable[str],
    components: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Detect invocations of shortened skills using ONLY `_measure.usage_evidence`."""
    short_set = {str(s).strip() for s in shortened_skills if isinstance(s, str) and s.strip()}
    if not short_set:
        return {"invoked": [], "restore_events": 0, "restore_overhead_tokens": 0}

    from _measure import usage_evidence  # noqa: PLC0415

    short_norm = {usage_evidence.normalize_ident(s): s for s in short_set}
    invoked: Set[str] = set()
    restore_events = 0
    restore_tokens = 0
    pending_skill_tool_ids: Dict[str, str] = {}
    known = dict(components) if components else None
    idx = usage_evidence.build_skill_index(known)

    def _match_shortened(candidate: str) -> Optional[str]:
        if candidate in short_set:
            return candidate
        bare = candidate.split(":")[-1]
        if bare in short_set:
            return bare
        n = usage_evidence.normalize_ident(candidate)
        if n in short_norm:
            return short_norm[n]
        return short_norm.get(usage_evidence.normalize_ident(bare))

    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        rtype = rec.get("type")
        if rtype == "user":
            for cmd_name, _ in usage_evidence.extract_slash_commands(dict(rec)):
                hit = _match_shortened(cmd_name)
                if hit:
                    invoked.add(hit)
                    restore_events += 1
            msg = rec.get("message")
            content = msg.get("content") if isinstance(msg, Mapping) else rec.get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, Mapping) and blk.get("type") == "tool_result":
                        tid = str(blk.get("tool_use_id") or "")
                        if tid and tid in pending_skill_tool_ids:
                            rc = blk.get("content")
                            txt = rc if isinstance(rc, str) else json.dumps(rc, ensure_ascii=False)
                            restore_tokens += _slp.estimate_tokens_fast(txt)
                            pending_skill_tool_ids.pop(tid, None)
        elif rtype == "assistant":
            msg = rec.get("message")
            content = msg.get("content") if isinstance(msg, Mapping) else rec.get("content")
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, Mapping) or blk.get("type") != "tool_use":
                        continue
                    if str(blk.get("name") or "") == "Skill":
                        inp = blk.get("input") if isinstance(blk.get("input"), Mapping) else {}
                        sk = str(inp.get("skill") or inp.get("name") or "").strip().lstrip("/")
                        hit = _match_shortened(sk)
                        if hit:
                            invoked.add(hit)
                            restore_events += 1
                            tid = str(blk.get("id") or "")
                            if tid:
                                pending_skill_tool_ids[tid] = hit
        for ind in usage_evidence.extract_indirect_skills(dict(rec), known, idx=idx):
            hit = _match_shortened(ind)
            if hit:
                invoked.add(hit)

    return {
        "invoked": sorted(invoked),
        "restore_events": restore_events,
        "restore_overhead_tokens": restore_tokens,
    }


def classify_from_facade(
    facade,
    *,
    now: Optional[datetime] = None,
    window_days: int = _slp.DEFAULT_WINDOW_DAYS,
    cwd: Optional[Path] = None,
    to_owned_keys: Iterable[str] = (),
    extra_used_skills: Iterable[str] = (),
) -> Tuple[Dict[str, Any], str]:
    """Compute skill classification + inventory digest ONLY from usage_evidence + usage_coverage."""
    from _measure import cleanup_targets as targets  # noqa: PLC0415
    from _measure import own_price_card, usage_coverage, usage_evidence  # noqa: PLC0415
    import skill_listing_settings as _sls  # noqa: PLC0415

    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    runtime = str(facade.detect_runtime() or "claude")

    components = facade.measure_components()
    cutoff = (now_dt - timedelta(days=window_days)).date().isoformat()
    used: Set[str] = set()
    db_cov: Dict[str, Any] = {
        "complete": False, "incomplete": True, "state": usage_coverage.STATE_UNKNOWN,
        "observed_days": [], "all_days": [], "earliest_day": None, "span_days": 0, "reasons": ["db_unavailable"],
    }
    try:
        conn = facade._open_trends_db_readonly(timeout=1.0)
        try:
            db_cov = usage_coverage.db_observed_history(conn, days=window_days, now=now_dt)
            tbl = own_price_card.own_table(facade, conn, "skill_daily")
            for (sk,) in conn.execute(
                f"SELECT DISTINCT skill FROM {tbl} WHERE date >= ? AND invocations > 0",
                (cutoff,),
            ).fetchall():
                if isinstance(sk, str) and sk:
                    used.add(sk)
        finally:
            conn.close()
    except Exception:
        pass

    live_info = usage_coverage.scan_live_usage(facade, cutoff, days=window_days)
    coverage = usage_coverage.assess_window_coverage(db_cov, live_info, days=window_days, now=now_dt)
    if live_info is not None and coverage.get("complete"):
        used.update(live_info.get("used") or ())
    else:
        used.update((components.get("skills") or {}).get("names") or ())
    for sk in (extra_used_skills or ()):
        if isinstance(sk, str) and sk.strip():
            used.add(sk.strip())

    used_dirs = usage_evidence.expand_used_skills(used, components)

    settings_data: Dict[str, Any] = {}
    project_root = Path(cwd) if cwd else Path.cwd()
    # External settings files only (user settings_data passed separately so TO-owned keys can be excluded).
    external_paths: List[Optional[Path]] = [
        _sls.managed_settings_path(),
        project_root / ".claude" / "settings.json",
        project_root / ".claude" / "settings.local.json",
    ]
    sp0 = getattr(facade, "SETTINGS_PATH", None)
    if sp0 is not None:
        sdata, sstatus = _slp._read_regular_json(Path(sp0), max_bytes=_sls.MAX_SETTINGS_BYTES)
        if sstatus == "ok" and isinstance(sdata, dict):
            settings_data = sdata

    try:
        docs = targets.dependencies(facade, settings_data, strict=True)
    except Exception:
        docs = None  # could not look: classify_skills keeps every description
    # Scrub TO's own applied `skillOverrides` entries from `settings.json`'s raw
    # dependency text so TO's own entries never falsely trigger `referenced_in_instructions`
    # on Day 2+, while preserving genuine references in hooks/permissions/user overrides.
    owned_set = {str(x).strip() for x in (to_owned_keys or ()) if isinstance(x, str) and x.strip()}
    if owned_set and sp0 is not None and isinstance(docs, dict) and isinstance(docs.get(None), str):
        try:
            raw_sp = Path(sp0).read_text(encoding="utf-8", errors="ignore")
            if raw_sp and raw_sp in docs[None]:
                sanitized = dict(settings_data)
                if isinstance(sanitized.get("skillOverrides"), dict):
                    sanitized["skillOverrides"] = {
                        k: v for k, v in sanitized["skillOverrides"].items()
                        if not (k in owned_set and v == "name-only")
                    }
                docs = dict(docs)
                docs[None] = docs[None].replace(raw_sp, json.dumps(sanitized, ensure_ascii=False), 1)
        except OSError:
            pass

    allowlist: List[str] = []
    cfg_path = getattr(facade, "CONFIG_PATH", None)
    if cfg_path is not None:
        cdata, cstatus = _slp._read_regular_json(Path(cfg_path), max_bytes=65536)
        if cstatus == "ok" and isinstance(cdata, dict):
            raw_al = cdata.get("skill_listing_keep_complete")
            if isinstance(raw_al, list):
                allowlist = [str(x) for x in raw_al if isinstance(x, str)]

    classification = classify_skills(
        components=components,
        coverage=coverage,
        used_dirs=used_dirs,
        docs=docs,
        skills_root=Path(facade.CLAUDE_DIR) / "skills",
        runtime=runtime,
        settings_data=settings_data,
        settings_paths=external_paths,
        to_owned_keys=to_owned_keys,
        extra_used_skills=extra_used_skills,
        keep_complete_allowlist=allowlist,
        own_check=lambda n: targets._own(facade, n),
        safe_name_check=targets._safe_name,
        referenced_check=targets._referenced,
        now=now_dt,
        window_days=window_days,
    )
    inv_digest = usage_evidence.inventory_generation(facade)
    return classification, inv_digest


def build_and_publish_from_facade(
    facade,
    *,
    now: Optional[datetime] = None,
    window_days: int = _slp.DEFAULT_WINDOW_DAYS,
    cwd: Optional[Path] = None,
) -> Dict[str, Any]:
    """Recompute and apply TO-owned skillOverrides to `~/.claude/settings.json`."""
    return _slp.apply_policy(
        facade,
        automatic=False,
        now=now,
        window_days=window_days,
        cwd=cwd,
        force=True,
    )
