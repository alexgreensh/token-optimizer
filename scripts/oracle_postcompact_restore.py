#!/usr/bin/env python3
"""Post-Compaction Restore Anatomy & Zero-Loss Headroom Oracle (aggregates only).

Reads an approved folder of exported main-session JSONL transcripts and:
  1. Decomposes every post-compaction epoch (epoch_full > 0) into disjoint
     host-controlled vs Token-Optimizer-controlled restore components:
       - Host: `host_compact_summary` (steered by PreCompact instructions),
         `host_restored_files_logged` (`file_post_compact`),
         `host_unlogged_restore_gap` (reconciled bit-for-bit with
         `scripts/oracle_attachments_other.py` -> `post_compaction_unlogged_restore`).
       - TO-controlled: `to_compact_restore_checkpoint` (split by closed-set
         section class: `hard_core`, `stale_completed`, `earlier_merge`,
         `duplicate_of_host`), `to_sessionstart_hints`,
         `to_postcompact_file_rereads`, `to_precompact_guidance`.
  2. Measures duplicate/oversized content TO re-injects after compaction
     (exact-hash repeats across compactions, verbatim overlap with the host's
     compaction summary and restored files, and stale/completed sections) vs
     actual later-turn model utilization in that post-compaction epoch.
  3. Prices the theoretical oracle ceiling vs the lossless lean-restore lever
     in reference billing units and % of reference bill.

Strict closed-set privacy check (`privacy_self_check(..., check_short=True)`).
Compatible with Python 3.9 and isolated stdlib-only invocation:
  python3 -I -S -B scripts/oracle_postcompact_restore.py <main_dir> [--aggregates-only] [--json]
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
_SKILL_SCRIPTS_DIR = _SCRIPTS_DIR.parent / "skills" / "token-optimizer" / "scripts"

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_attachments_other_parts as _att_parts
    from scripts import oracle_postcompact_rereads as _rereads
    from scripts import oracle_savings_hunt_parts as _hunt
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_attachments_other_parts as _att_parts
    import oracle_postcompact_rereads as _rereads
    import oracle_savings_hunt_parts as _hunt
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_session as _sess

SCHEMA_VERSION = 1
MULT_FRESH = _att_parts.MULT_FRESH
MULT_READ = _att_parts.MULT_READ
MULT_WRITE_5M = _att_parts.MULT_WRITE_5M
MULT_WRITE_1H = _att_parts.MULT_WRITE_1H
MULT_OUTPUT = _att_parts.MULT_OUTPUT

# Closed-set post-compaction restore components: (owner, controllability, mechanism).
COMPONENT_META: dict[str, tuple[str, str, str]] = {
    "host_compact_summary": (
        "host_steered_by_to", "to_prompt_steered_host",
        "precompact_guidance_trims_summary",
    ),
    "host_restored_files_logged": (
        "host_compaction", "to_hook_controllable",
        "dedupe_restore_vs_host_files",
    ),
    "host_unlogged_restore_gap": (
        "host_compaction", "to_hook_controllable",
        "lean_restore_cuts_unlogged_rebuild",
    ),
    "to_compact_restore_checkpoint": (
        "token_optimizer_hook", "to_hook_controllable",
        "lean_deduped_byte_stable_restore",
    ),
    "to_sessionstart_hints": (
        "token_optimizer_hook", "to_hook_controllable",
        "suppress_dup_postcompact_hints",
    ),
    "to_postcompact_file_rereads": (
        "model_after_read_cache_clear", "to_hook_controllable",
        "skip_rereads_of_restored_files",
    ),
    "to_precompact_guidance": (
        "token_optimizer_hook", "to_hook_controllable",
        "concise_precompact_guidance",
    ),
}

COMPONENTS: tuple[str, ...] = tuple(COMPONENT_META.keys())

RESTORE_SECTION_CLASSES: tuple[str, ...] = (
    "hard_core",
    "stale_completed",
    "earlier_merge",
    "duplicate_of_host",
    "other_section",
)

_HARD_CORE_HEADINGS: frozenset[str] = frozenset({
    "next action",
    "last assistant statement (no tracked next step)",
    "current direction",
    "active task",
    "user constraints",
    "key decisions",
    "modified files",
    "open questions",
    "active plan",
})

_STALE_SECTION_HEADINGS: frozenset[str] = frozenset({
    "session began",
    "context quality",
    "checks run",
    "error context",
    "recently read",
    "verified facts",
    "dead ends",
    "assumptions",
    "agent state",
    "archived tool results",
    "continuation",
})

_TO_RESTORE_RE = re.compile(
    r"\[Token Optimizer\]\s*Post-compact recovery\b|\[RECOVERED DATA\s*-\s*context only",
    re.IGNORECASE,
)
_TO_HINT_RE = re.compile(
    r"\[Token Optimizer\]\s*(?:Code map:|Prior tool outputs:|Cross-session checkpoint|Context quality|Read cache)",
    re.IGNORECASE,
)
_TO_PRECOMPACT_RE = re.compile(r"COMPACTION GUIDANCE\s*\(", re.IGNORECASE)
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z]:\\|/|~/|\./)[^\s\"'<>|,;()]{3,200}")

_META_STRINGS: set[str] = set()
for _cid, (_own, _ctrl, _mech) in COMPONENT_META.items():
    _META_STRINGS.update((_cid, _own, _ctrl, _mech))

ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset(
    {
        "schema_version", "aggregates_only", "estimator", "estimate_tokens_3.3_ascii_1.0_cjk",
        "corpus", "main_sessions", "subagent_sessions_skipped", "sessions_with_compaction",
        "compaction_epochs", "main_requests_with_usage", "post_compact_requests",
        "main_reference_bill_units", "claude", "codex", "unknown", "sessions_by_runtime",
        "section_1_restore_anatomy", "by_component", "owner", "controllability",
        "zero_loss_mechanism", "events", "arrival_tokens", "carried_tokens",
        "reconciled_other_tokens", "arrival_units", "carry_units", "total_units",
        "pct_of_bill", "exact_repeat_events", "duplicate_of_host_tokens",
        "used_events", "unused_events", "used_rate_pct", "unused_rate_pct",
        "unused_units", "unused_pct_of_bill",
        "section_2_to_checkpoint_sections", "by_section_class", "tokens", "units",
        "pct_of_to_restore", "used_sections", "unused_sections",
        "section_3_oracle_ceiling_and_lever", "unlogged_post_compact_tokens",
        "unlogged_post_compact_units", "unlogged_post_compact_pct_of_bill",
        "oracle_zero_loss_ceiling_units", "oracle_zero_loss_ceiling_pct",
        "to_direct_restore_total_units", "to_direct_restore_pct_of_bill",
        "to_duplicate_and_stale_units", "to_duplicate_and_stale_pct",
        "lean_restore_saved_tokens", "lean_restore_saved_units",
        "lean_restore_saved_pct_of_bill", "lean_restore_token_reduction_pct",
        "postcompact_reread_redundant_units", "postcompact_reread_redundant_pct",
        "residual_host_gap_units", "residual_host_gap_pct_of_bill",
        "reconciliation_exact", "privacy_self_check", "passed",
    }
    | _META_STRINGS
    | set(RESTORE_SECTION_CLASSES)
    | _rereads.ALLOWED_REREAD_STRINGS
)


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def _norm_line(line: str) -> str:
    return " ".join(str(line or "").strip().lower().split())


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                txt = blk.get("text") or blk.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    if isinstance(content, dict):
        return _extract_text(content.get("content") or content.get("text") or "")
    return ""


def _parse_checkpoint_sections(text: str) -> list[tuple[str, str]]:
    """Split a TO post-compact recovery block into (section_title, section_text) pairs."""
    out: list[tuple[str, str]] = []
    cur_title = ""
    cur_lines: list[str] = []
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("## "):
            if cur_title or cur_lines:
                out.append((cur_title, "\n".join(cur_lines).strip()))
            cur_title = s[3:].strip()
            cur_lines = [raw]
        elif "[RECOVERED DATA - earlier checkpoint saves" in s:
            if cur_title or cur_lines:
                out.append((cur_title, "\n".join(cur_lines).strip()))
            cur_title = "Earlier checkpoint context"
            cur_lines = [raw]
        else:
            cur_lines.append(raw)
    if cur_title or cur_lines:
        out.append((cur_title, "\n".join(cur_lines).strip()))
    return [(t, b) for t, b in out if b]


def _classify_section(title: str, body: str, host_summary_norm: str) -> tuple[str, int]:
    """Return (section_class, duplicate_tokens_vs_host)."""
    low = title.strip().lower()
    dup_tok = 0
    if host_summary_norm:
        dup_lines = [
            ln for ln in body.splitlines()
            if not ln.strip().startswith("## ")
            and len(_norm_line(ln.lstrip("-*• "))) >= 24
            and _norm_line(ln.lstrip("-*• ")) in host_summary_norm
        ]
        if dup_lines:
            dup_tok = _replay.estimate("\n".join(dup_lines))

    if "earlier checkpoint" in low:
        return "earlier_merge", dup_tok
    if low in _HARD_CORE_HEADINGS:
        return "hard_core", dup_tok
    if low == "requirements":
        done_lines = [ln for ln in body.splitlines() if ln.strip().startswith("- [x]")]
        open_lines = [
            ln for ln in body.splitlines()
            if ln.strip().startswith("- ") and not ln.strip().startswith("- [x]")
        ]
        if done_lines and not open_lines:
            return "stale_completed", dup_tok
        return ("hard_core" if open_lines else "stale_completed"), dup_tok
    if low in _STALE_SECTION_HEADINGS:
        return "stale_completed", dup_tok
    if not low:
        return "other_section", dup_tok
    return "other_section", dup_tok


@dataclass
class RestoreItem:
    component: str
    epoch_full: int
    arrival_req_idx: int
    tokens: int
    duplicate_of_host_tokens: int = 0
    is_exact_repeat: bool = False
    hint_idents: frozenset[str] = field(default_factory=frozenset)
    hint_paths: frozenset[str] = field(default_factory=frozenset)
    hint_chunks: tuple[str, ...] = ()
    used_in_epoch: bool = False
    turns_carried: int = 0
    arrival_mult: float = MULT_WRITE_1H
    carry_mults: list[float] = field(default_factory=list)
    lean_saved_tokens: int = 0


@dataclass
class SectionSample:
    section_class: str
    epoch_full: int
    arrival_req_idx: int
    tokens: int
    duplicate_tokens: int
    hint_idents: frozenset[str] = field(default_factory=frozenset)
    hint_paths: frozenset[str] = field(default_factory=frozenset)
    hint_chunks: tuple[str, ...] = ()
    used_in_epoch: bool = False
    arrival_mult: float = MULT_WRITE_1H
    carry_mults: list[float] = field(default_factory=list)


def _simulate_lean_saved_tokens(text: str, host_summary: str, host_files: set[str]) -> int:
    """Estimate tokens saved by lean post-compact restore on a captured TO restore block."""
    try:
        if str(_SKILL_SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(_SKILL_SCRIPTS_DIR))
        import postcompact_restore as _pcr  # noqa: PLC0415
        res = _pcr.compact_restore_text(
            text,
            host_summary=host_summary,
            host_restored_files=host_files,
        )
        return max(0, int(res.get("tokens_saved") or 0))
    except Exception:
        # Conservative fallback if lever module not yet imported.
        raw_tok = _replay.estimate(text)
        host_norm = _norm_line(host_summary)
        saved = 0
        for title, sec_body in _parse_checkpoint_sections(text):
            cls, dup_tok = _classify_section(title, sec_body, host_norm)
            if cls in ("stale_completed", "earlier_merge"):
                saved += max(0, _replay.estimate(sec_body) - 18)
            elif dup_tok > 0:
                saved += dup_tok
        return min(raw_tok, saved)


class PostCompactObserver:
    """Single-pass observer pairing AttachmentDeepObserver with post-compact restore dissection."""

    def __init__(self, path: Path, session_idx: int = 0) -> None:
        self.path = path
        self.att_obs = _att_parts.AttachmentDeepObserver(path)
        self.reread_tracker = _rereads.ReReadTracker(session_idx=session_idx)
        self.is_subagent = False
        self.items: list[RestoreItem] = []
        self.sections: list[SectionSample] = []
        self.compaction_epochs: set[int] = set()

        self._epoch_full: int = 0
        self._cur_req_idx: int = -1
        self._epoch_turn_count: int = 0
        self._precompact_read_path_hashes: set[str] = set()
        self._epoch_host_summary: dict[int, str] = {}
        self._epoch_host_files: dict[int, set[str]] = {}
        self._seen_component_hashes: dict[str, set[str]] = {}

    def on_boundary(self, btype: str, epoch_full: int, epoch_any: int) -> None:
        self.att_obs.on_boundary(btype, epoch_full, epoch_any)
        self.reread_tracker.on_boundary(btype, epoch_full)
        if btype == "full_compaction":
            self._epoch_full = epoch_full
            self._epoch_turn_count = 0
            self.compaction_epochs.add(epoch_full)

    def _add_item(
        self,
        component: str,
        text: str,
        *,
        tokens: Optional[int] = None,
        dup_host_tok: int = 0,
        lean_saved: int = 0,
    ) -> None:
        tok = _replay.estimate_billed(text) if tokens is None else int(tokens)
        if tok <= 0:
            return
        chash = _hunt.sha16(f"{component}:{text.strip()}")
        seen = self._seen_component_hashes.setdefault(component, set())
        is_rep = chash in seen
        seen.add(chash)
        idents, chunks = _hunt.extract_distinctive_markers(text, max_idents=48, max_chunks=20)
        paths = frozenset(_hunt.extract_file_paths_hashed(text))
        self.items.append(RestoreItem(
            component=component,
            epoch_full=self._epoch_full,
            arrival_req_idx=self._cur_req_idx + 1,
            tokens=tok,
            duplicate_of_host_tokens=min(tok, max(0, int(dup_host_tok))),
            is_exact_repeat=is_rep,
            hint_idents=idents,
            hint_paths=paths,
            hint_chunks=chunks,
            lean_saved_tokens=min(tok, max(0, int(lean_saved))),
        ))

    def _inspect_to_restore_block(self, text: str) -> None:
        host_sum = self._epoch_host_summary.get(self._epoch_full, "")
        host_files = self._epoch_host_files.get(self._epoch_full, set())
        host_norm = _norm_line(host_sum)
        total_dup = 0
        for title, sec_body in _parse_checkpoint_sections(text):
            sec_tok = _replay.estimate_billed(sec_body)
            if sec_tok <= 0:
                continue
            cls, dup_tok = _classify_section(title, sec_body, host_norm)
            total_dup += dup_tok
            idents, chunks = _hunt.extract_distinctive_markers(sec_body, max_idents=32, max_chunks=12)
            paths = frozenset(_hunt.extract_file_paths_hashed(sec_body))
            self.sections.append(SectionSample(
                section_class=cls,
                epoch_full=self._epoch_full,
                arrival_req_idx=self._cur_req_idx + 1,
                tokens=sec_tok,
                duplicate_tokens=dup_tok,
                hint_idents=idents,
                hint_paths=paths,
                hint_chunks=chunks,
            ))
        lean_saved = _simulate_lean_saved_tokens(text, host_sum, host_files)
        self._add_item(
            "to_compact_restore_checkpoint",
            text,
            dup_host_tok=total_dup,
            lean_saved=lean_saved,
        )

    def on_tool_start(
        self, host: str, key: str, name: str, args: dict[str, Any], batch_id: int, row: dict[str, Any],
    ) -> None:
        self.att_obs.on_tool_start(host, key, name, args, batch_id, row)
        if isinstance(args, dict):
            self.reread_tracker.on_tool_start(name, args)
        if name == "Read" and isinstance(args, dict):
            fp = args.get("file_path") or args.get("path")
            if isinstance(fp, str) and fp.strip():
                h = _hunt.sha16("path:" + fp.strip().replace("\\", "/").lower())
                if self._epoch_full == 0:
                    self._precompact_read_path_hashes.add(h)

    def on_tool_result(
        self, host: str, key: str, call: Any, raw: str, rec_call: Any, batch_id: int, row: dict[str, Any],
    ) -> None:
        self.att_obs.on_tool_result(host, key, call, raw, rec_call, batch_id, row)
        cname = getattr(call, "name", "")
        args = getattr(call, "args", None) or {}
        sized = None
        if cname == "Read" and isinstance(args, dict):
            sized = self.reread_tracker.on_read_result(args, call.result)
        elif cname == "Bash" and rec_call is not None:
            for ri in (getattr(rec_call, "reads", None) or ()):
                self.reread_tracker.on_bash_read_result(ri, call.result)
        if self._epoch_full <= 0 or self._epoch_turn_count > 5:
            return
        if cname != "Read":
            return
        fp = args.get("file_path") or args.get("path") if isinstance(args, dict) else None
        if isinstance(fp, str) and fp.strip():
            norm_p = fp.strip().replace("\\", "/").lower()
            h = _hunt.sha16("path:" + norm_p)
            if h in self._precompact_read_path_hashes:
                host_files = self._epoch_host_files.get(self._epoch_full, set())
                item_tok = sized.total_tokens if sized is not None else _replay.estimate_billed(getattr(call, "result", raw))
                item_txt = sized.clean_text if sized is not None else raw
                dup_tok = item_tok if norm_p in host_files else 0
                self._add_item(
                    "to_postcompact_file_rereads",
                    item_txt,
                    tokens=item_tok,
                    dup_host_tok=dup_tok,
                )

    def on_row(self, row: dict[str, Any], raw_line: str, line_no: int, session_cwd: str) -> None:
        self.att_obs.on_row(row, raw_line, line_no, session_cwd)
        self.is_subagent = self.att_obs.is_subagent
        rtype = row.get("type")

        if self._epoch_full <= 0:
            # Capture PreCompact guidance if logged before the boundary.
            if rtype == "attachment" and isinstance(row.get("attachment"), dict):
                txt, _, _, _ = _att_parts._extract_attachment_text_and_media(row["attachment"])
                if _TO_PRECOMPACT_RE.search(txt):
                    self._add_item("to_precompact_guidance", txt)
            return

        if rtype == "user" and isinstance(row.get("message"), dict):
            s_u = _replay.size_content(row["message"].get("content"))
            txt = s_u.clean_text
            if s_u.total_tokens <= 0:
                return
            if bool(row.get("isCompactSummary")) or (
                self._epoch_turn_count == 0
                and "This session is being continued from a previous conversation" in txt[:220]
            ):
                self._epoch_host_summary[self._epoch_full] = (
                    (self._epoch_host_summary.get(self._epoch_full, "") + "\n" + txt).strip()
                )
                self._add_item("host_compact_summary", txt, tokens=s_u.total_tokens)
            elif _TO_RESTORE_RE.search(txt):
                self._inspect_to_restore_block(txt)
            elif _TO_HINT_RE.search(txt):
                self._add_item("to_sessionstart_hints", txt, tokens=s_u.total_tokens, lean_saved=s_u.total_tokens)
            return

        if rtype == "attachment" and isinstance(row.get("attachment"), dict):
            att = row["attachment"]
            atype = str(att.get("type") or "").strip().lower()
            txt, media_tok, _, _ = _att_parts._extract_attachment_text_and_media(att)
            tok = (_replay.estimate(txt) if txt.strip() else 0) + media_tok
            if tok <= 0:
                return
            if atype in ("compact_file_reference", "post_compact_file", "restored_file"):
                fset = self._epoch_host_files.setdefault(self._epoch_full, set())
                for k in ("file_path", "path", "filename"):
                    val = att.get(k)
                    if isinstance(val, str) and val.strip():
                        np = val.strip().replace("\\", "/").lower()
                        fset.add(np)
                        self.reread_tracker.on_host_restored_file(self._epoch_full, np, txt)
                for m in _PATH_TOKEN_RE.findall(txt):
                    fset.add(m.replace("\\", "/").lower())
                self._add_item("host_restored_files_logged", txt, tokens=tok)
            elif _TO_RESTORE_RE.search(txt):
                self._inspect_to_restore_block(txt)
            elif _TO_HINT_RE.search(txt):
                self._add_item("to_sessionstart_hints", txt, tokens=tok, lean_saved=tok)
            elif _TO_PRECOMPACT_RE.search(txt):
                self._add_item("to_precompact_guidance", txt, tokens=tok)

    def on_request_created(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self.att_obs.on_request_created(rec, row, pending)
        self.reread_tracker.on_request(rec.req_index, rec.epoch_full)
        self._cur_req_idx = rec.req_index
        self._epoch_full = rec.epoch_full
        if rec.epoch_full > 0:
            self._epoch_turn_count += 1

    def on_request_updated(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self.att_obs.on_request_updated(rec, row, pending)


def _evaluate_usage(obs: PostCompactObserver, usage_snaps: list[_att_parts.DeepRequestSnapshot]) -> None:
    if not usage_snaps:
        return
    req_pos = {s.req_index: idx for idx, s in enumerate(usage_snaps)}

    def _first_pos(req_idx: int) -> Optional[int]:
        if req_idx in req_pos:
            return req_pos[req_idx]
        for idx, s in enumerate(usage_snaps):
            if s.req_index >= req_idx:
                return idx
        return None

    traces = [obs.att_obs.turn_traces.get(s.req_index) for s in usage_snaps]

    def _check_used(arr_pos: int, later: list[int], paths: frozenset[str],
                    idents: frozenset[str], chunks: tuple[str, ...]) -> bool:
        for pos in [arr_pos] + later:
            tr = traces[pos]
            if not tr:
                continue
            if paths and (tr.file_path_hashes & paths):
                return True
            txt = tr.searchable_text
            if txt and (
                (idents and any(ident in txt for ident in idents))
                or (chunks and any(ch in txt for ch in chunks))
            ):
                return True
        return False

    for item in obs.items:
        arr_pos = _first_pos(item.arrival_req_idx)
        if arr_pos is None:
            continue
        arr_snap = usage_snaps[arr_pos]
        item.arrival_mult = _att_parts.req_arrival_mult(arr_snap)
        later = [
            i for i in range(arr_pos + 1, len(usage_snaps))
            if usage_snaps[i].epoch_full == arr_snap.epoch_full
        ]
        item.turns_carried = len(later)
        item.carry_mults = [_att_parts.req_carry_mult(usage_snaps[i]) for i in later]
        item.used_in_epoch = _check_used(arr_pos, later, item.hint_paths, item.hint_idents, item.hint_chunks)

    for sec in obs.sections:
        arr_pos = _first_pos(sec.arrival_req_idx)
        if arr_pos is None:
            continue
        arr_snap = usage_snaps[arr_pos]
        sec.arrival_mult = _att_parts.req_arrival_mult(arr_snap)
        later = [
            i for i in range(arr_pos + 1, len(usage_snaps))
            if usage_snaps[i].epoch_full == arr_snap.epoch_full
        ]
        sec.carry_mults = [_att_parts.req_carry_mult(usage_snaps[i]) for i in later]
        sec.used_in_epoch = _check_used(arr_pos, later, sec.hint_paths, sec.hint_idents, sec.hint_chunks)


def analyze_postcompact_restore(main_dir: Path) -> tuple[dict[str, Any], list[Path]]:
    paths = list(_replay.exports(main_dir))
    if not paths:
        raise ValueError("no_transcripts")

    seen: set[Path] = set()
    all_paths: list[Path] = []
    rt_counts: Counter = Counter()
    skipped_sub = 0
    sessions_data: list[tuple[PostCompactObserver, list[_att_parts.DeepRequestSnapshot], str, float]] = []

    for p in paths:
        rp = p.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        all_paths.append(p)
        obs = PostCompactObserver(p, session_idx=len(sessions_data))
        sess = _sess.parse_session(p, observer=obs)
        if not sess.calls and sess.counts["api_requests"] == 0:
            continue
        if obs.is_subagent:
            skipped_sub += 1
            continue
        snaps = [obs.att_obs.snapshots[r.req_index] for r in sess.requests if r.req_index in obs.att_obs.snapshots]
        usage_snaps = [s for s in snaps if s.has_usage]
        _evaluate_usage(obs, usage_snaps)
        obs.reread_tracker.finalize_usage(usage_snaps, obs.att_obs.turn_traces)
        ref_u = sum(s.ref_units for s in usage_snaps)
        rt = sess.runtime or "unknown"
        rt_counts[rt] += 1
        sessions_data.append((obs, usage_snaps, rt, ref_u))

    if not sessions_data:
        raise ValueError("no_nonempty_sessions")

    main_bill = sum(ref for _, _, _, ref in sessions_data)
    main_reqs = sum(len(snaps) for _, snaps, _, _ in sessions_data)
    post_reqs = sum(sum(1 for s in snaps if s.epoch_full > 0) for _, snaps, _, _ in sessions_data)
    sessions_with_comp = sum(1 for obs, snaps, _, _ in sessions_data if obs.compaction_epochs or any(s.epoch_full > 0 for s in snaps))
    comp_epochs = sum(len(obs.compaction_epochs | {s.epoch_full for s in snaps if s.epoch_full > 0}) for obs, snaps, _, _ in sessions_data)

    # Reconcile exact post_compaction_unlogged_restore via oracle_attachments_other_parts.
    unlogged_post_tok = 0
    reconcile_ok = True
    for _obs, usage_snaps, _rt, _ref in sessions_data:
        sparts, srem = _att_parts.decompose_other_for_session(usage_snaps)
        if sum(sparts.values()) != srem:
            reconcile_ok = False
        unlogged_post_tok += int(sparts["post_compaction_unlogged_restore"])
    unlogged_post_u = round(unlogged_post_tok * MULT_READ, 2)

    by_comp: dict[str, dict[str, Any]] = {}
    for cid in COMPONENTS:
        own, ctrl, mech = COMPONENT_META[cid]
        by_comp[cid] = {
            "owner": own,
            "controllability": ctrl,
            "zero_loss_mechanism": mech,
            "events": 0,
            "exact_repeat_events": 0,
            "arrival_tokens": 0,
            "carried_tokens": 0,
            "reconciled_other_tokens": 0,
            "duplicate_of_host_tokens": 0,
            "arrival_units": 0.0,
            "carry_units": 0.0,
            "total_units": 0.0,
            "pct_of_bill": 0.0,
            "used_events": 0,
            "unused_events": 0,
            "used_rate_pct": 0.0,
            "unused_rate_pct": 0.0,
            "unused_units": 0.0,
            "unused_pct_of_bill": 0.0,
        }

    by_comp["host_unlogged_restore_gap"]["reconciled_other_tokens"] = unlogged_post_tok
    by_comp["host_unlogged_restore_gap"]["carried_tokens"] = unlogged_post_tok
    by_comp["host_unlogged_restore_gap"]["carry_units"] = unlogged_post_u
    by_comp["host_unlogged_restore_gap"]["total_units"] = unlogged_post_u
    by_comp["host_unlogged_restore_gap"]["pct_of_bill"] = _pct(unlogged_post_u, main_bill)
    by_comp["host_unlogged_restore_gap"]["events"] = comp_epochs

    lean_saved_tok = 0
    lean_saved_u = 0.0
    to_raw_tok = 0
    reread_redundant_u = 0.0

    for obs, _snaps, _rt, _ref in sessions_data:
        for it in obs.items:
            b = by_comp[it.component]
            arr_u = it.tokens * it.arrival_mult
            carry_u = sum(it.tokens * m for m in it.carry_mults)
            tot_u = arr_u + carry_u
            b["events"] += 1
            if it.is_exact_repeat:
                b["exact_repeat_events"] += 1
            b["arrival_tokens"] += it.tokens
            b["carried_tokens"] += it.tokens * it.turns_carried
            b["duplicate_of_host_tokens"] += it.duplicate_of_host_tokens
            b["arrival_units"] += arr_u
            b["carry_units"] += carry_u
            b["total_units"] += tot_u
            if it.used_in_epoch:
                b["used_events"] += 1
            else:
                b["unused_events"] += 1
                b["unused_units"] += tot_u
            if it.component == "to_compact_restore_checkpoint":
                to_raw_tok += it.tokens
            if it.lean_saved_tokens > 0:
                lean_saved_tok += it.lean_saved_tokens
                lean_saved_u += it.lean_saved_tokens * it.arrival_mult + sum(
                    it.lean_saved_tokens * m for m in it.carry_mults
                )
            if it.component == "to_postcompact_file_rereads" and it.duplicate_of_host_tokens > 0:
                reread_redundant_u += tot_u

    for cid, b in by_comp.items():
        if cid == "host_unlogged_restore_gap":
            continue
        b["arrival_units"] = round(b["arrival_units"], 2)
        b["carry_units"] = round(b["carry_units"], 2)
        b["total_units"] = round(b["total_units"], 2)
        b["pct_of_bill"] = _pct(b["total_units"], main_bill)
        b["unused_units"] = round(b["unused_units"], 2)
        b["unused_pct_of_bill"] = _pct(b["unused_units"], main_bill)
        tot_ev = b["used_events"] + b["unused_events"]
        b["used_rate_pct"] = _pct(b["used_events"], tot_ev)
        b["unused_rate_pct"] = _pct(b["unused_events"], tot_ev)

    by_sec: dict[str, dict[str, Any]] = {
        sc: {
            "tokens": 0,
            "units": 0.0,
            "pct_of_to_restore": 0.0,
            "used_sections": 0,
            "unused_sections": 0,
            "used_rate_pct": 0.0,
        }
        for sc in RESTORE_SECTION_CLASSES
    }
    sec_tot_tok = 0
    for obs, _snaps, _rt, _ref in sessions_data:
        for sec in obs.sections:
            net_tok = max(0, sec.tokens - sec.duplicate_tokens)
            mult_sum = sec.arrival_mult + sum(sec.carry_mults)
            if sec.duplicate_tokens > 0:
                db = by_sec["duplicate_of_host"]
                db["tokens"] += sec.duplicate_tokens
                db["units"] += sec.duplicate_tokens * mult_sum
                if sec.used_in_epoch:
                    db["used_sections"] += 1
                else:
                    db["unused_sections"] += 1
                sec_tot_tok += sec.duplicate_tokens
            if net_tok > 0:
                sb = by_sec[sec.section_class]
                sb["tokens"] += net_tok
                sb["units"] += net_tok * mult_sum
                if sec.used_in_epoch:
                    sb["used_sections"] += 1
                else:
                    sb["unused_sections"] += 1
                sec_tot_tok += net_tok

    for sb in by_sec.values():
        sb["units"] = round(sb["units"], 2)
        sb["pct_of_to_restore"] = _pct(sb["tokens"], sec_tot_tok)
        n_sec = sb["used_sections"] + sb["unused_sections"]
        sb["used_rate_pct"] = _pct(sb["used_sections"], n_sec)

    to_direct_u = round(
        by_comp["to_compact_restore_checkpoint"]["total_units"]
        + by_comp["to_sessionstart_hints"]["total_units"]
        + by_comp["to_precompact_guidance"]["total_units"],
        2,
    )
    to_dup_stale_u = round(
        by_sec["duplicate_of_host"]["units"]
        + by_sec["stale_completed"]["units"]
        + by_sec["earlier_merge"]["units"]
        + by_comp["to_sessionstart_hints"]["total_units"],
        2,
    )
    lean_saved_u = round(lean_saved_u, 2)
    all_reread_events = [
        ev for obs, _snaps, _rt, _ref in sessions_data for ev in obs.reread_tracker.events
    ]
    session_bills = {
        obs.reread_tracker.session_idx: ref for obs, _snaps, _rt, ref in sessions_data
    }
    s4_skepticism = _rereads.build_skepticism_report(
        all_reread_events,
        main_bill=main_bill,
        compacted_sessions=sessions_with_comp,
        session_bills=session_bills,
    )
    honest_lever_u = max(
        0.0,
        float(s4_skepticism["option_pricing"]["combined_zero_loss_lever"]["net_saved_units"]),
    )
    reread_redundant_u = round(max(reread_redundant_u, honest_lever_u), 2)
    oracle_zl_u = round(unlogged_post_u * 0.5 + lean_saved_u + reread_redundant_u, 2)
    residual_host_u = round(max(0.0, unlogged_post_u - (unlogged_post_u * 0.5)), 2)

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "aggregates_only": True,
        "estimator": "estimate_tokens_3.3_ascii_1.0_cjk",
        "corpus": {
            "main_sessions": len(sessions_data),
            "subagent_sessions_skipped": skipped_sub,
            "sessions_by_runtime": {k: rt_counts[k] for k in sorted(rt_counts)},
            "sessions_with_compaction": sessions_with_comp,
            "compaction_epochs": comp_epochs,
            "main_requests_with_usage": main_reqs,
            "post_compact_requests": post_reqs,
            "main_reference_bill_units": round(main_bill, 2),
        },
        "section_1_restore_anatomy": {
            "by_component": by_comp,
        },
        "section_2_to_checkpoint_sections": {
            "by_section_class": by_sec,
        },
        "section_3_oracle_ceiling_and_lever": {
            "unlogged_post_compact_tokens": unlogged_post_tok,
            "unlogged_post_compact_units": unlogged_post_u,
            "unlogged_post_compact_pct_of_bill": _pct(unlogged_post_u, main_bill),
            "oracle_zero_loss_ceiling_units": oracle_zl_u,
            "oracle_zero_loss_ceiling_pct": _pct(oracle_zl_u, main_bill),
            "to_direct_restore_total_units": to_direct_u,
            "to_direct_restore_pct_of_bill": _pct(to_direct_u, main_bill),
            "to_duplicate_and_stale_units": to_dup_stale_u,
            "to_duplicate_and_stale_pct": _pct(to_dup_stale_u, main_bill),
            "lean_restore_saved_tokens": lean_saved_tok,
            "lean_restore_saved_units": lean_saved_u,
            "lean_restore_saved_pct_of_bill": _pct(lean_saved_u, main_bill),
            "lean_restore_token_reduction_pct": _pct(lean_saved_tok, to_raw_tok),
            "postcompact_reread_redundant_units": reread_redundant_u,
            "postcompact_reread_redundant_pct": _pct(reread_redundant_u, main_bill),
            "residual_host_gap_units": residual_host_u,
            "residual_host_gap_pct_of_bill": _pct(residual_host_u, main_bill),
            "reconciliation_exact": reconcile_ok,
        },
        "section_4_reread_skepticism": s4_skepticism,
        "privacy_self_check": "passed",
    }
    return report, all_paths


def format_report(report: dict[str, Any]) -> str:
    c = report["corpus"]
    s1 = report["section_1_restore_anatomy"]["by_component"]
    s2 = report["section_2_to_checkpoint_sections"]["by_section_class"]
    s3 = report["section_3_oracle_ceiling_and_lever"]

    lines = [
        "Post-Compaction Restore Anatomy & Headroom Oracle (aggregates only)",
        f"Corpus: main={c['main_sessions']}, compacted_sessions={c['sessions_with_compaction']}, "
        f"epochs={c['compaction_epochs']}, post_reqs={c['post_compact_requests']} of {c['main_requests_with_usage']}, "
        f"ref_bill_units={c['main_reference_bill_units']:.2f}",
        "",
        "1. Post-Compaction Restore Anatomy (Host vs TO-controlled)",
    ]
    for cid in COMPONENTS:
        b = s1[cid]
        lines.append(
            f"  {cid:30} owner={b['owner']:20} ev={b['events']:4} "
            f"arr_tok={b['arrival_tokens']:9} carry_tok={b['carried_tokens']:10} "
            f"dup_host={b['duplicate_of_host_tokens']:7} used={b['used_rate_pct']:5.1f}% "
            f"units={b['total_units']:10.2f} bill={b['pct_of_bill']:5.2f}%"
        )

    lines.extend(["", "2. TO Checkpoint Restore Sections (Utilization vs Waste)"])
    for sc in RESTORE_SECTION_CLASSES:
        b = s2[sc]
        lines.append(
            f"  {sc:20} tok={b['tokens']:8} share={b['pct_of_to_restore']:5.1f}% "
            f"used={b['used_rate_pct']:5.1f}% units={b['units']:10.2f}"
        )

    lines.extend([
        "",
        "3. Oracle Ceiling & Lean-Restore Lever Summary",
        f"  post_compaction_unlogged_restore: tok={s3['unlogged_post_compact_tokens']} "
        f"units={s3['unlogged_post_compact_units']:.2f} "
        f"({s3['unlogged_post_compact_pct_of_bill']:.2f}% of bill, exact={s3['reconciliation_exact']})",
        f"  TO direct restore total: units={s3['to_direct_restore_total_units']:.2f} "
        f"({s3['to_direct_restore_pct_of_bill']:.2f}% of bill), dup+stale={s3['to_duplicate_and_stale_units']:.2f} "
        f"({s3['to_duplicate_and_stale_pct']:.2f}%)",
        f"  Lean restore simulated: saved_tok={s3['lean_restore_saved_tokens']} "
        f"({s3['lean_restore_token_reduction_pct']:.1f}% of TO restore), "
        f"units={s3['lean_restore_saved_units']:.2f} ({s3['lean_restore_saved_pct_of_bill']:.2f}% of bill)",
        f"  Redundant post-compact file re-reads: units={s3['postcompact_reread_redundant_units']:.2f} "
        f"({s3['postcompact_reread_redundant_pct']:.2f}% of bill)",
        f"  Oracle zero-loss ceiling: units={s3['oracle_zero_loss_ceiling_units']:.2f} "
        f"({s3['oracle_zero_loss_ceiling_pct']:.2f}% of bill), "
        f"residual_host_gap={s3['residual_host_gap_units']:.2f} ({s3['residual_host_gap_pct_of_bill']:.2f}%)",
    ])
    if isinstance(report.get("section_4_reread_skepticism"), dict):
        lines.extend(_rereads.format_skepticism_section(report["section_4_reread_skepticism"]))
    lines.append(f"Privacy self-check: {report['privacy_self_check']}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Privacy-safe post-compaction restore anatomy & headroom oracle (aggregates only)."
    )
    parser.add_argument("folder", type=Path, help="Approved exported main-session transcript directory.")
    parser.add_argument("--aggregates-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        report, paths = analyze_postcompact_restore(args.folder)
        rendered = (json.dumps(report, indent=2, sort_keys=True) + "\n") if args.json else format_report(report)
        _fmt.privacy_self_check(
            rendered,
            report,
            paths,
            allowed_strings=ALLOWED_REPORT_STRINGS,
            check_short=True,
        )
    except _fmt.PrivacyCheckError:
        sys.stderr.write("oracle-postcompact-restore: privacy_self_check_failed\n")
        return 4
    except Exception:
        sys.stderr.write("oracle-postcompact-restore: evaluation_failed\n")
        return 2

    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
