"""Per-file instruction-layer prefix audit and cross-layer exact-duplicate detector.

Extends Token Optimizer's existing instruction-file audit (measure_components,
subscription_audits, prefix_cost) with:
  - Canonical layer discovery across global, home, global rules, ancestor project,
    project, project local, project rules, @imports, and MEMORY.md (with symlink
    dedup and path-scoped rule exclusion).
  - Exact-duplicate paragraph detection across distinct always-loaded layers
    (respecting YAML frontmatter, fenced code blocks, and HTML comments).
  - Per-file priced-units report of every instruction file riding every request
    (limit units, expected units/session, weekly window share, duplicate units).
  - SKILL.md `disable-model-invocation: true` frontmatter helpers.

Lives outside `_measure/` mandatory hook sources (0 ms hot-path latency added).
Compatible with Python 3.9 (stdlib only).
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
from pathlib import Path
import re
import stat
from typing import Any

MIN_DUP_CHARS = 60
MIN_DUP_TOKENS = 15

MUTABLE_LAYERS = frozenset({
    "global", "home", "global_rules", "ancestor_project",
    "project", "project_local", "project_rules",
})

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_HRULE_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_DISABLE_MODEL_INV_RE = re.compile(
    r"^(disable-model-invocation\s*:\s*)([^\n#]*)(.*)$",
    re.IGNORECASE,
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def is_regular_non_symlink(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def read_text_and_bytes(path: Path) -> tuple[bytes, str] | None:
    try:
        raw = path.read_bytes()
        return raw, raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def estimate_tokens_text(facade, text: str) -> int:
    if not text:
        return 0
    try:
        from token_estimate import estimate_tokens  # noqa: PLC0415
        return int(estimate_tokens(text))
    except Exception:
        cpt = float(getattr(facade, "CHARS_PER_TOKEN", 4.0) or 4.0)
        return max(1, int(len(text) / cpt))


def _detect_eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _normalize_para(block: str) -> str:
    return "\n".join(line.rstrip() for line in block.strip().splitlines())


def _is_protected_block(norm: str, est_tokens: int) -> bool:
    if not norm or len(norm) < MIN_DUP_CHARS or est_tokens < MIN_DUP_TOKENS:
        return True
    non_empty = [line.lstrip() for line in norm.splitlines() if line.strip()]
    if not non_empty:
        return True
    if all(line.startswith("#") or _HRULE_RE.match(line) for line in non_empty):
        return True
    if norm.count("<!--") != norm.count("-->"):
        return True
    return False


def _outside_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    """(what the model still sees of this line, is a comment open after it)."""
    seen: list[str] = []
    rest = line
    while rest:
        if in_comment:
            _, closed, rest = rest.partition("-->")
            if not closed:
                break
            in_comment = False
            continue
        # A marker quoted as `code` opens nothing.
        start = _CODE_SPAN_RE.sub(lambda m: "x" * len(m.group(0)), rest).find("<!--")
        if start < 0:
            seen.append(rest)
            break
        seen.append(rest[:start])
        rest, in_comment = rest[start + 4:], True
    return "".join(seen), in_comment


def _next_fence(line: str, fence: str | None) -> str | None:
    """The code fence that is open after this line."""
    m = _FENCE_RE.match(line.rstrip("\r\n"))
    if not m:
        return fence
    marker, info = m.group(1), m.group(2)
    if fence is None:
        return None if marker[0] == "`" and "`" in info else marker
    closes = marker[0] == fence[0] and len(marker) >= len(fence) and not info.strip()
    return None if closes else fence


def split_markdown_blocks(text: str, facade=None) -> list[dict[str, Any]]:
    """Split markdown into logical blocks preserving frontmatter, fences, and line spans.

    Claude Code strips HTML comments before the model reads the file, so a block in
    (or partly in) a comment is protected: it is no live copy, and it is left alone.
    """
    clean = text[1:] if text.startswith("\ufeff") else text
    lines = clean.splitlines(keepends=True)
    n = len(lines)
    blocks: list[dict[str, Any]] = []
    idx = 0

    if n >= 2 and lines[0].strip() == "---":
        end_fm = next((j for j in range(1, n) if lines[j].strip() == "---"), None)
        if end_fm is not None:
            raw_fm = "".join(lines[:end_fm + 1])
            norm_fm = _normalize_para(raw_fm)
            blocks.append({
                "start_line": 1, "end_line": end_fm + 1, "raw": raw_fm,
                "norm": norm_fm, "hash": sha256_text(norm_fm),
                "tokens": estimate_tokens_text(facade, raw_fm),
                "protected": True, "blank": False,
            })
            idx = end_fm + 1

    in_fence: str | None = None
    in_comment = False
    cur_start: int | None = None
    cur_lines: list[str] = []
    cur_seen: list[str] = []
    cut_by_comment = False

    def _flush(end_idx: int) -> None:
        nonlocal cur_start, cut_by_comment
        if cur_start is None or not cur_lines:
            return
        raw = "".join(cur_lines)
        norm = _normalize_para(raw)
        tok = estimate_tokens_text(facade, norm)
        hidden = cut_by_comment or in_comment or len("".join(cur_seen).strip()) < MIN_DUP_CHARS
        blocks.append({
            "start_line": cur_start + 1, "end_line": end_idx, "raw": raw,
            "norm": norm, "hash": sha256_text(norm), "tokens": tok,
            "protected": hidden or _is_protected_block(norm, tok), "blank": False,
        })
        cur_start = None
        cut_by_comment = False
        cur_lines.clear()
        cur_seen.clear()

    while idx < n:
        line = lines[idx]
        if in_fence is None and not line.strip():
            _flush(idx)
            blank_start = idx
            while idx < n and not lines[idx].strip():
                idx += 1
            blocks.append({
                "start_line": blank_start + 1, "end_line": idx,
                "raw": "".join(lines[blank_start:idx]), "norm": "", "hash": "",
                "tokens": 0, "protected": True, "blank": True,
            })
            continue
        if cur_start is None:
            cur_start = idx
            cut_by_comment = in_comment
        cur_lines.append(line)
        was_fence = in_fence
        if not in_comment:
            in_fence = _next_fence(line, in_fence)
        if was_fence or in_fence:
            cur_seen.append(line)
        else:
            seen, in_comment = _outside_comments(line, in_comment)
            cur_seen.append(seen)
        idx += 1
    _flush(n)
    return blocks


def remove_duplicate_paragraphs(text: str, target_hashes: set[str], facade=None) -> tuple[str, int]:
    """Remove non-protected blocks whose hash is in target_hashes, preserving EOLs & BOM."""
    if not target_hashes:
        return text, 0
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    eol = _detect_eol(text)
    blocks = split_markdown_blocks(text, facade=facade)
    kept: list[dict[str, Any]] = []
    removed = 0
    for blk in blocks:
        if not blk["blank"] and not blk["protected"] and blk["hash"] in target_hashes:
            removed += 1
            continue
        kept.append(blk)
    if removed == 0:
        return text, 0

    out_parts: list[str] = []
    prev_blank = False
    for blk in kept:
        if blk["blank"]:
            if not out_parts or prev_blank:
                continue
            out_parts.append(eol)
            prev_blank = True
        else:
            out_parts.append(blk["raw"])
            prev_blank = False
    while out_parts and not out_parts[-1].strip():
        out_parts.pop()
    result = bom + "".join(out_parts)
    if text.endswith(("\n", "\r\n")) and result and not result.endswith(("\n", "\r\n")):
        result += eol
    return result, removed


def has_disable_model_invocation(text: str) -> bool:
    """True when SKILL.md YAML frontmatter already sets disable-model-invocation: true."""
    clean = text.lstrip("\ufeff")
    if not clean.startswith("---"):
        return False
    lines = clean.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = _DISABLE_MODEL_INV_RE.match(line.strip())
        if m and m.group(2).strip().strip("'\"").lower() == "true":
            return True
    return False


def add_disable_model_invocation(raw_bytes: bytes) -> bytes | None:
    """Add `disable-model-invocation: true` to SKILL.md YAML frontmatter, preserving body & EOLs."""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if has_disable_model_invocation(text):
        return None
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    body = text[1:] if bom else text
    eol = _detect_eol(body)
    lines = body.splitlines(keepends=True)

    if lines and lines[0].strip() == "---":
        end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end_idx is not None:
            for i in range(1, end_idx):
                m = _DISABLE_MODEL_INV_RE.match(lines[i].strip())
                if m:
                    indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
                    lines[i] = f"{indent}disable-model-invocation: true{m.group(3)}{eol}"
                    return (bom + "".join(lines)).encode("utf-8")
            lines.insert(end_idx, f"disable-model-invocation: true{eol}")
            return (bom + "".join(lines)).encode("utf-8")

    return (bom + f"---{eol}disable-model-invocation: true{eol}---{eol}{eol}" + body).encode("utf-8")


def _has_paths_frontmatter_text(text: str) -> bool:
    clean = text.lstrip("\ufeff")
    if clean.startswith("---"):
        end = clean.find("---", 3)
        if end > 0:
            return "paths:" in clean[3:end]
    return False


def _detect_imports_in_text(source_path: Path, text: str) -> list[Path]:
    imports: list[Path] = []
    base_dir = source_path.parent.resolve()
    pattern = re.compile(r"^@(\S+\.(?:md|txt|yaml|yml|json))\s*$", re.MULTILINE)
    for match in pattern.finditer(text):
        try:
            resolved = (base_dir / match.group(1)).resolve()
            resolved.relative_to(base_dir)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            imports.append(resolved)
    return imports


def _resolve_memory_md(facade) -> Path | None:
    projects_base = facade.CLAUDE_DIR / "projects"
    candidates: list[Path] = []
    try:
        home_proj = facade._encode_project_dir_name(str(facade.HOME))
        candidates.append(projects_base / home_proj / "memory" / "MEMORY.md")
    except Exception:
        home_proj = ""
    try:
        pdir = facade.find_projects_dir(allow_mtime_guess=False)
        if pdir and pdir.name != home_proj:
            candidates.append(pdir / "memory" / "MEMORY.md")
    except Exception:
        pass
    return next((c for c in candidates if c.is_file()), None)


def _expand_braces(glob: str) -> list[str]:
    """"a/{b,c}" -> ["a/b", "a/c"]; fnmatch has no braces."""
    m = re.search(r"\{([^{}]*)\}", glob)
    if not m or glob.count("{") > 4:
        return [glob]
    return [one for part in m.group(1).split(",") for one in _expand_braces(glob[:m.start()] + part + glob[m.end():])]


def _excluded_paths(facade) -> list[str]:
    """claudeMdExcludes globs from every settings file: Claude Code never loads these."""
    globs: list[str] = []
    try:
        for path in facade._settings_env_paths():
            value = (facade._load_settings_file(path) or {}).get("claudeMdExcludes")
            globs += [g for g in value if isinstance(g, str)] if isinstance(value, list) else []
    except Exception:
        pass
    return [one for g in globs for one in _expand_braces(g)]


def collect_instruction_layers(facade, cwd: Path | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect all always-loaded instruction layers in canonical precedence order, plus path-scoped rules."""
    from _measure import project_md_walk  # noqa: PLC0415

    base_cwd = Path(cwd) if cwd is not None else Path.cwd()
    home = getattr(facade, "HOME", None)
    homes = project_md_walk.homes(facade) if home is not None else ()
    seen_real: set[Path] = set()
    always_loaded: list[dict[str, Any]] = []
    path_scoped_rules: list[dict[str, Any]] = []
    import_sources: list[tuple[Path, str]] = []
    excluded = _excluded_paths(facade)

    def _is_home_dir(p: Path) -> bool:
        if homes:
            return project_md_walk.is_home(facade, p, homes)
        try:
            return p.resolve() == Path.home().resolve()
        except OSError:
            return False

    def _add_file(layer: str, path: Path, *, max_lines: int | None = None) -> None:
        if not path.is_file():
            return
        try:
            real = path.resolve()
        except OSError:
            real = path
        if real in seen_real or any(fnmatch.fnmatch(str(p), g) for g in excluded for p in (path, real)):
            return
        loaded = read_text_and_bytes(path)
        if loaded is None:
            return
        raw_bytes, text = loaded
        seen_real.add(real)
        lines = text.splitlines()
        eff_text = "\n".join(lines[:max_lines]) if (max_lines is not None and len(lines) > max_lines) else text
        always_loaded.append({
            "layer": layer, "path": str(path), "real_path": str(real),
            "is_symlink": path.is_symlink(),
            "mutable": layer in MUTABLE_LAYERS and is_regular_non_symlink(path),
            "lines": len(lines),
            "loaded_lines": min(len(lines), max_lines) if max_lines is not None else len(lines),
            "tokens": estimate_tokens_text(facade, eff_text),
            "sha256": sha256_bytes(raw_bytes), "raw_bytes": raw_bytes, "text": text,
        })
        if layer in ("global", "home", "ancestor_project", "project", "project_local"):
            import_sources.append((path, text))

    def _scan_rules(layer: str, rules_dir: Path) -> None:
        if not rules_dir.is_dir():
            return
        for rf in sorted(rules_dir.rglob("*.md")):
            if not rf.is_file():
                continue
            loaded = read_text_and_bytes(rf)
            if loaded is None:
                continue
            if _has_paths_frontmatter_text(loaded[1]):
                path_scoped_rules.append({
                    "layer": layer, "path": str(rf), "always_loaded": False,
                    "tokens_on_disk": estimate_tokens_text(facade, loaded[1]), "tokens": 0,
                })
            else:
                _add_file(layer, rf)

    _add_file("global", facade.CLAUDE_DIR / "CLAUDE.md")
    if getattr(facade, "HOME", None):
        _add_file("home", Path(facade.HOME) / "CLAUDE.md")
    global_rules_dir = facade.CLAUDE_DIR / "rules"
    _scan_rules("global_rules", global_rules_dir)

    for parent in reversed(list(base_cwd.parents)[:3]):
        if _is_home_dir(parent):
            continue
        _add_file("ancestor_project", parent / "CLAUDE.md")
        _add_file("ancestor_project", parent / ".claude" / "CLAUDE.md")

    if not _is_home_dir(base_cwd):
        _add_file("project", base_cwd / "CLAUDE.md")
        _add_file("project", base_cwd / ".claude" / "CLAUDE.md")
        _add_file("project_local", base_cwd / "CLAUDE.local.md")

    proj_rules_dir = base_cwd / ".claude" / "rules"
    if proj_rules_dir.is_dir() and proj_rules_dir.resolve() != global_rules_dir.resolve():
        _scan_rules("project_rules", proj_rules_dir)

    for src_path, src_text in import_sources:
        for imp_path in _detect_imports_in_text(src_path, src_text):
            _add_file("imported", imp_path)

    mem_path = _resolve_memory_md(facade)
    if mem_path is not None:
        _add_file("memory", mem_path, max_lines=200)

    return always_loaded, path_scoped_rules


def find_cross_layer_duplicates(layer_files: list[dict[str, Any]], facade=None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Identify exact duplicate paragraphs across distinct always-loaded instruction layers."""
    canonical_by_hash: dict[str, dict[str, Any]] = {}
    groups_by_hash: dict[str, dict[str, Any]] = {}
    per_file_dups: dict[str, dict[str, Any]] = {}
    holders: dict[str, list[tuple[str, str]]] = {}

    for entry in layer_files:
        fpath = entry["path"]
        per_file_dups[fpath] = {
            "duplicate_paragraphs": 0, "duplicate_tokens": 0,
            "hashes": set(), "canonical_sources": {}, "holders": {},
        }
        seen_local: set[str] = set()
        for blk in split_markdown_blocks(entry["text"], facade=facade):
            if blk["blank"] or blk["protected"]:
                continue
            ph = blk["hash"]
            if ph in seen_local:
                continue
            seen_local.add(ph)
            earlier = holders.setdefault(ph, [])
            canon = canonical_by_hash.get(ph)
            if canon is None:
                canonical_by_hash[ph] = {
                    "path": fpath, "layer": entry["layer"], "sha256": entry["sha256"],
                    "start_line": blk["start_line"], "tokens": blk["tokens"],
                    "is_symlink": entry["is_symlink"],
                }
            elif canon["path"] != fpath:
                grp = groups_by_hash.setdefault(ph, {
                    "paragraph_sha256": ph, "canonical_path": canon["path"],
                    "canonical_layer": canon["layer"], "canonical_line": canon["start_line"],
                    "tokens_per_copy": blk["tokens"], "redundant_occurrences": [],
                })
                grp["redundant_occurrences"].append({
                    "path": fpath, "layer": entry["layer"],
                    "start_line": blk["start_line"], "end_line": blk["end_line"],
                    "tokens": blk["tokens"], "mutable": entry["mutable"] and not canon["is_symlink"],
                })
                pf = per_file_dups[fpath]
                pf["duplicate_paragraphs"] += 1
                pf["duplicate_tokens"] += blk["tokens"]
                pf["hashes"].add(ph)
                pf["canonical_sources"][canon["path"]] = canon["sha256"]
                pf["holders"][ph] = list(earlier)
            earlier.append((fpath, entry["sha256"]))

    groups = sorted(
        groups_by_hash.values(),
        key=lambda g: (-g["tokens_per_copy"] * len(g["redundant_occurrences"]), g["canonical_path"], g["canonical_line"]),
    )
    return groups, per_file_dups


def _price_tokens(facade, activity: dict[str, Any], tokens: int) -> tuple[float, float | None, float]:
    """Return (window_limit_units, expected_units_per_session, weekly_window_share_pct)."""
    from _measure import limit_units as lu, prefix_cost  # noqa: PLC0415

    tok = max(0, int(tokens or 0))
    req_by_model = activity.get("requests_by_model") or {}
    wr_by_model = activity.get("writes_events_by_model") or {}
    denom = float(activity.get("denominator_units") or 0.0)
    if tok <= 0 or not req_by_model:
        return 0.0, None, 0.0
    comp_units = 0.0
    for model, n_req in req_by_model.items():
        n_wr = int(wr_by_model.get(model, 0) or 0)
        res = lu.limit_units({
            "model": model, "input": 0,
            "cache_read": tok * int(n_req), "cache_write_1h": tok * n_wr, "output": 0,
        }, facade=facade)
        if not res.get("priced"):
            return 0.0, None, 0.0
        comp_units += float(res["units"])
    ups = prefix_cost.expected_units_per_session(facade, activity, tok)
    share = round((comp_units / denom * 100.0), 2) if denom > 0 else 0.0
    return round(comp_units, 2), ups, share


def build_instruction_report(
    facade,
    conn=None,
    *,
    days: int = 30,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Build per-file priced-units report of every instruction file riding every request."""
    from _measure import prefix_cost  # noqa: PLC0415

    close_conn = False
    activity: dict[str, Any] = {
        "requests_by_model": {}, "writes_events_by_model": {},
        "denominator_units": 0.0, "unpriced_tokens": 0, "total_requests": 0, "sessions": 0,
    }
    try:
        if conn is None:
            conn = facade._open_trends_db_readonly(timeout=1.0)
            close_conn = True
        activity = prefix_cost._ledger_activity(facade, conn, days)
    except Exception:
        pass
    finally:
        if close_conn and conn is not None:
            conn.close()

    layer_files, path_scoped = collect_instruction_layers(facade, cwd=cwd)
    dup_groups, per_file_dups = find_cross_layer_duplicates(layer_files, facade=facade)

    file_rows: list[dict[str, Any]] = []
    total_tokens = 0
    total_units = 0.0
    total_dup_tokens = 0
    total_mutable_dup_tokens = 0

    for entry in layer_files:
        pf = per_file_dups[entry["path"]]
        tok, dup_tok = entry["tokens"], pf["duplicate_tokens"]
        lu_val, ups, share = _price_tokens(facade, activity, tok)
        _, dup_ups, _ = _price_tokens(facade, activity, dup_tok)
        total_tokens += tok
        total_units += lu_val
        total_dup_tokens += dup_tok
        if entry["mutable"] and dup_tok > 0:
            total_mutable_dup_tokens += dup_tok
        file_rows.append({
            "layer": entry["layer"], "path": entry["path"],
            "always_loaded": True, "mutable": entry["mutable"],
            "lines": entry["lines"], "loaded_lines": entry["loaded_lines"],
            "tokens": tok, "duplicate_paragraphs": pf["duplicate_paragraphs"],
            "duplicate_tokens": dup_tok, "limit_units": lu_val,
            "expected_units_per_session": ups,
            "duplicate_expected_units_per_session": dup_ups,
            "weekly_window_share_pct": share,
        })

    file_rows.sort(key=lambda r: (-(r["expected_units_per_session"] or 0.0), -r["tokens"], r["path"]))
    priced_groups = []
    for grp in dup_groups:
        savable = grp["tokens_per_copy"] * len(grp["redundant_occurrences"])
        _, grp_ups, _ = _price_tokens(facade, activity, savable)
        priced_groups.append({
            **grp, "savable_tokens_per_request": savable, "expected_units_per_session": grp_ups,
        })

    _, total_ups, total_share = _price_tokens(facade, activity, total_tokens)
    _, total_dup_ups, _ = _price_tokens(facade, activity, total_dup_tokens)
    _, mutable_dup_ups, _ = _price_tokens(facade, activity, total_mutable_dup_tokens)

    return {
        "schema_version": 1, "advisory": True, "auto_applied": False,
        "days": days, "sessions": int(activity.get("sessions") or 0),
        "total_requests": int(activity.get("total_requests") or 0),
        "total_files": len(file_rows), "total_tokens": total_tokens,
        "total_limit_units": round(total_units, 2),
        "total_expected_units_per_session": total_ups,
        "total_weekly_window_share_pct": total_share,
        "total_duplicate_paragraphs": sum(r["duplicate_paragraphs"] for r in file_rows),
        "total_duplicate_tokens_per_request": total_dup_tokens,
        "total_duplicate_expected_units_per_session": total_dup_ups,
        "actionable_duplicate_tokens_per_request": total_mutable_dup_tokens,
        "actionable_duplicate_expected_units_per_session": mutable_dup_ups,
        "files": file_rows, "path_scoped_rules": path_scoped,
        "duplicate_groups": priced_groups, "approved_apply_command": "measure.py apply-safe",
    }


def render_instruction_report(report: dict[str, Any], home_str: str = "") -> str:
    """Format a concise per-file table of always-loaded instruction files and exact duplicates."""
    def _short(p: str) -> str:
        return p.replace(home_str, "~") if home_str else p

    ups = report.get("total_expected_units_per_session")
    ups_txt = f"{ups:.1f} units/session" if ups is not None else "unpriced (no session history)"
    lines = [
        f"Instruction Files Riding Every Request ({report['total_files']} files, "
        f"{report['total_tokens']:,} tokens/req, {ups_txt}, {report['total_weekly_window_share_pct']:.2f}% of window):",
    ]
    for r in report["files"]:
        r_ups = f"{r['expected_units_per_session']:.1f} u/sess" if r["expected_units_per_session"] is not None else "unpriced"
        dup_part = f", dup={r['duplicate_tokens']:,} tok ({r['duplicate_paragraphs']} para)" if r["duplicate_tokens"] else ""
        lines.append(
            f"  [{r['layer']:16}] {_short(r['path'])}: {r['tokens']:,} tok ({r['lines']} lines), "
            f"{r_ups} ({r['weekly_window_share_pct']:.2f}%){dup_part}"
        )
    if report["path_scoped_rules"]:
        lines.append(f"  Path-scoped rules (0 always-loaded tokens): {len(report['path_scoped_rules'])} file(s)")
    if report["total_duplicate_tokens_per_request"] > 0:
        d_ups = report.get("actionable_duplicate_expected_units_per_session")
        d_txt = f", ~{d_ups:.1f} units/session" if d_ups is not None else ""
        lines.append(
            f"Exact Cross-Layer Duplicates (zero-loss): {report['total_duplicate_paragraphs']} paragraph(s), "
            f"{report['actionable_duplicate_tokens_per_request']:,} actionable tokens/req{d_txt}. "
            f"Review & apply with: {report['approved_apply_command']}"
        )
    else:
        lines.append("Exact Cross-Layer Duplicates: 0 found across always-loaded instruction layers.")
    return "\n".join(lines) + "\n"


def main(facade, args: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="measure.py instruction-audit", allow_abbrev=False)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--days", type=int, default=30)
    opts = parser.parse_args(args)
    report = build_instruction_report(facade, days=max(1, opts.days))
    if opts.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_instruction_report(report, home_str=str(getattr(facade, "HOME", ""))), end="")
    return 0
