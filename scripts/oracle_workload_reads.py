"""File-read extraction (Read, sed, cat, nl, head, tail, pipelines, multi-file cat)
with exact character spans and privacy-safe failure diagnostics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import oracle_workload_parse as _parse
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import oracle_workload_parse as _parse

_READ_NUMBERED_RE = re.compile(r"^\s*(\d+)(?:\u2192|\t)(.*)$")
_NL_NUMBERED_RE = re.compile(r"^\s*(\d+)\t(.*)$")
_SED_PART_RE = re.compile(r"^(\d+)(?:\s*,\s*(\d+|\$))?\s*p$")
_SED_QUIT_RE = re.compile(r"^\d+\s*q$")
_MULTI_HEADER_RE = re.compile(r"^==> (.+) <==$")

READ_COMMAND_FAMILIES = frozenset({"cat", "sed", "gsed", "nl", "head", "tail", "bat", "less", "more"})


@dataclass
class FileReadInfo:
    file_key: str
    ext: str
    is_full_file: bool
    line_range: Optional[tuple[int, int]]
    lines: list[tuple[int, str, str]]  # (line_no, text, raw_line_no_eol)
    line_spans: list[tuple[int, int]] = field(default_factory=list)
    span_in_body: bool = False
    body_text: Optional[str] = None


@dataclass
class MultiFileCatInfo:
    file_keys: list[str]
    exts: list[str]
    body_lines: list[tuple[str, tuple[int, int]]]
    span_in_body: bool = False
    body_text: Optional[str] = None


@dataclass
class ReadExtraction:
    is_read_candidate: bool = False
    reads: list[FileReadInfo] = field(default_factory=list)
    multi_cat: Optional[MultiFileCatInfo] = None
    failure_reason: Optional[str] = None
    nonzero_exit: bool = False


def _line_spans_of(body: str, base_offset: int) -> list[tuple[str, tuple[int, int]]]:
    out: list[tuple[str, tuple[int, int]]] = []
    pos = base_offset
    for ln_ke in body.splitlines(keepends=True):
        end = pos + len(ln_ke)
        text, _ = _parse.split_line_eol(ln_ke)
        out.append((text, (pos, end)))
        pos = end
    return out


def _parse_numbered_lines(
    line_items: list[tuple[str, tuple[int, int]]],
    pattern: re.Pattern,
) -> Optional[tuple[list[tuple[int, str, str]], list[tuple[int, int]]]]:
    if not line_items:
        return [], []
    parsed: list[tuple[int, str, str]] = []
    spans: list[tuple[int, int]] = []
    for raw_ln, span in line_items:
        m = pattern.match(raw_ln)
        if m:
            parsed.append((int(m.group(1)), m.group(2), raw_ln))
            spans.append(span)
    if len(parsed) >= max(1, int(len(line_items) * 0.7)):
        return parsed, spans
    return None


def _parse_sed_script(scripts: list[str]) -> tuple[Optional[list[tuple[int, Optional[int]]]], Optional[str]]:
    ranges: list[tuple[int, Optional[int]]] = []
    for script in scripts:
        for part in script.split(";"):
            p = part.strip()
            if not p or _SED_QUIT_RE.match(p):
                continue
            m = _SED_PART_RE.match(p)
            if not m:
                return None, "sed_non_print_or_transform"
            start = int(m.group(1))
            if start < 1:
                return None, "sed_ambiguous_script"
            end_tok = m.group(2)
            if end_tok is None:
                end: Optional[int] = start
            elif end_tok == "$":
                end = None
            else:
                end = int(end_tok)
                if end < start:
                    return None, "sed_ambiguous_script"
            if ranges:
                _, prev_e = ranges[-1]
                if prev_e is None or start <= prev_e:
                    return None, "sed_ambiguous_script"
            ranges.append((start, end))
    if not ranges:
        return None, "sed_non_print_or_transform"
    return ranges, None


def _parse_sed_stage(stage: list[str]) -> tuple[Optional[list[tuple[int, Optional[int]]]], list[str], Optional[str]]:
    args, has_redir = _parse.strip_stderr_redirects(stage[1:])
    if has_redir:
        return None, [], "stdout_redirect"
    has_n, scripts, files = False, [], []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-i", "--in-place") or a.startswith("-i"):
            return None, [], "sed_in_place"
        if a == "-n":
            has_n = True
        elif a == "-e" and i + 1 < len(args):
            scripts.append(args[i + 1])
            i += 1
        elif a in ("-f", "--file") and i + 1 < len(args):
            return None, [], "sed_ambiguous_script"
        elif a.startswith("-") and not a.startswith("--"):
            if "i" in a[1:]:
                return None, [], "sed_in_place"
            if "n" in a[1:]:
                has_n = True
        elif not scripts:
            scripts.append(a)
        else:
            files.append(a)
        i += 1
    if not has_n or not scripts:
        return None, files, "sed_non_print_or_transform"
    ranges, err = _parse_sed_script(scripts)
    if err or not ranges:
        return None, files, err or "sed_ambiguous_script"
    return ranges, files, None


def _extract_file_args(args: list[str], value_flags: frozenset[str] = frozenset()) -> tuple[list[str], bool]:
    clean, has_redir = _parse.strip_stderr_redirects(args)
    if has_redir:
        return [], True
    files: list[str] = []
    i = 0
    while i < len(clean):
        a = clean[i]
        if a == "--":
            files.extend(clean[i + 1:])
            break
        if a in value_flags:
            i += 2
            continue
        if not a.startswith("-"):
            files.append(a)
        i += 1
    return files, False


def _assign_sed_ranges(
    fk: str,
    ranges: list[tuple[int, Optional[int]]],
    line_items: list[tuple[str, tuple[int, int]]],
    span_in_body: bool,
    body_text: Optional[str],
) -> tuple[Optional[FileReadInfo], Optional[str]]:
    if len(ranges) == 1:
        start, end = ranges[0]
        lines = [(start + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
        spans = [sp for _, sp in line_items]
        is_full = start == 1 and end is None
        lr = (lines[0][0], lines[-1][0]) if lines else (start, end if end is not None else start)
        return FileReadInfo(fk, _parse.safe_ext(fk), is_full, lr, lines, spans, span_in_body, body_text), None

    fixed_needed = sum((e - s + 1) for s, e in ranges if e is not None)
    has_eof = ranges[-1][1] is None
    if (not has_eof and len(line_items) != fixed_needed) or (has_eof and len(line_items) < fixed_needed):
        return None, "chained_ambiguous_partition"
    lines_out: list[tuple[int, str, str]] = []
    spans_out: list[tuple[int, int]] = []
    cursor = 0
    for start, end in ranges:
        if end is None:
            seg = line_items[cursor:]
            cursor = len(line_items)
        else:
            cnt = end - start + 1
            seg = line_items[cursor:cursor + cnt]
            cursor += cnt
        for offset, (ln, sp) in enumerate(seg):
            lines_out.append((start + offset, ln, ln))
            spans_out.append(sp)
    return FileReadInfo(fk, _parse.safe_ext(fk), False, None, lines_out, spans_out, span_in_body, body_text), None


def _parse_tail_plus_start(args: list[str]) -> Optional[int]:
    for idx, a in enumerate(args):
        if a == "-n" and idx + 1 < len(args) and args[idx + 1].startswith("+") and args[idx + 1][1:].isdigit():
            return int(args[idx + 1][1:])
        if re.fullmatch(r"-n\+\d+", a):
            return int(a[3:])
        if re.fullmatch(r"\+\d+", a):
            return int(a[1:])
    return None


def _split_multi_headers(
    line_items: list[tuple[str, tuple[int, int]]],
    cwd: str,
    start_line: int,
    span_in_body: bool,
    body_text: Optional[str],
) -> Optional[list[FileReadInfo]]:
    sections: list[tuple[str, list[tuple[str, tuple[int, int]]]]] = []
    cur_path: Optional[str] = None
    cur_items: list[tuple[str, tuple[int, int]]] = []
    for ln, sp in line_items:
        m = _MULTI_HEADER_RE.match(ln)
        if m:
            if cur_path is not None:
                if cur_items and cur_items[-1][0] == "":
                    cur_items = cur_items[:-1]
                sections.append((cur_path, cur_items))
            cur_path, cur_items = m.group(1).strip(), []
        elif cur_path is not None:
            cur_items.append((ln, sp))
    if cur_path is not None:
        sections.append((cur_path, cur_items))
    if not sections:
        return None
    reads: list[FileReadInfo] = []
    for p, items in sections:
        fk = _parse.norm_path(p, cwd)
        lines = [(start_line + idx, txt, txt) for idx, (txt, _) in enumerate(items)]
        spans = [sp for _, sp in items]
        lr = (lines[0][0], lines[-1][0]) if lines else None
        reads.append(FileReadInfo(fk, _parse.safe_ext(fk), False, lr, lines, spans, span_in_body, body_text))
    return reads


def _extract_pipe_read(
    first: list[str],
    second: list[str],
    prog: str,
    cwd: str,
    line_items: list[tuple[str, tuple[int, int]]],
    span_in_body: bool,
    body_text: Optional[str],
) -> ReadExtraction:
    prog2 = second[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if prog2 == "gsed":
        prog2 = "sed"
    if prog in ("cat", "nl") and prog2 == "sed":
        files, redir = _extract_file_args(first[1:], frozenset({"-b", "-s", "-w", "-v", "-i"}))
        ranges, sed_files, err = _parse_sed_stage(second)
        if redir:
            return ReadExtraction(True, failure_reason="stdout_redirect")
        if err or not ranges or sed_files or len(files) != 1:
            return ReadExtraction(True, failure_reason=err or "unsupported_pipeline")
        fk = _parse.norm_path(files[0], cwd)
        num = _parse_numbered_lines(line_items, _NL_NUMBERED_RE)
        if num is not None:
            parsed, spans = num
            lr = (parsed[0][0], parsed[-1][0]) if (parsed and len(ranges) == 1) else None
            return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), False, lr, parsed, spans, span_in_body, body_text)])
        ri, aerr = _assign_sed_ranges(fk, ranges, line_items, span_in_body, body_text)
        return ReadExtraction(True, [ri] if ri else [], failure_reason=aerr)
    if prog in ("cat", "nl") and prog2 in ("head", "tail"):
        files, redir = _extract_file_args(first[1:], frozenset({"-b", "-s", "-w", "-v", "-i"}))
        if redir or len(files) != 1:
            return ReadExtraction(True, failure_reason="stdout_redirect" if redir else "unsupported_pipeline")
        start_ln = 1 if prog2 == "head" else _parse_tail_plus_start(second[1:])
        if start_ln is None:
            return ReadExtraction(True, failure_reason="tail_from_eof_unknown_line")
        fk = _parse.norm_path(files[0], cwd)
        num = _parse_numbered_lines(line_items, _NL_NUMBERED_RE) if prog == "nl" else None
        if num is not None:
            parsed, spans = num
        else:
            parsed = [(start_ln + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
            spans = [sp for _, sp in line_items]
        lr = (parsed[0][0], parsed[-1][0]) if parsed else None
        return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), False, lr, parsed, spans, span_in_body, body_text)])
    if prog == "sed" and prog2 in ("head", "nl"):
        ranges, files, err = _parse_sed_stage(first)
        if err or not ranges or len(ranges) != 1 or len(files) != 1:
            return ReadExtraction(True, failure_reason=err or "unsupported_pipeline")
        fk = _parse.norm_path(files[0], cwd)
        start_ln = ranges[0][0]
        num = _parse_numbered_lines(line_items, _NL_NUMBERED_RE) if prog2 == "nl" else None
        if num is not None:
            parsed = [(start_ln + idx, txt, raw_ln) for idx, (_, txt, raw_ln) in enumerate(num[0])]
            spans = num[1]
        else:
            parsed = [(start_ln + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
            spans = [sp for _, sp in line_items]
        lr = (parsed[0][0], parsed[-1][0]) if parsed else None
        return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), False, lr, parsed, spans, span_in_body, body_text)])
    if prog == "head" and prog2 == "tail":
        files, redir = _extract_file_args(first[1:], frozenset({"-n", "-c", "--lines", "--bytes"}))
        start_ln = _parse_tail_plus_start(second[1:])
        if redir or len(files) != 1 or start_ln is None:
            return ReadExtraction(True, failure_reason="tail_from_eof_unknown_line" if start_ln is None else "unsupported_pipeline")
        fk = _parse.norm_path(files[0], cwd)
        parsed = [(start_ln + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
        spans = [sp for _, sp in line_items]
        lr = (parsed[0][0], parsed[-1][0]) if parsed else None
        return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), False, lr, parsed, spans, span_in_body, body_text)])
    return ReadExtraction(True, failure_reason="unsupported_pipeline")


def _extract_chained_sed(
    stages: list[tuple[str, list[str]]],
    cwd: str,
    line_items: list[tuple[str, tuple[int, int]]],
    span_in_body: bool,
    body_text: Optional[str],
) -> ReadExtraction:
    parsed_stages: list[tuple[str, list[tuple[int, Optional[int]]]]] = []
    for idx, (_, st) in enumerate(stages):
        sp_prog = st[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
        if sp_prog not in ("sed", "gsed"):
            return ReadExtraction(True, failure_reason="chained_non_read")
        ranges, files, err = _parse_sed_stage(st)
        if err or not ranges or len(files) != 1:
            return ReadExtraction(True, failure_reason=err or "chained_ambiguous_partition")
        if idx < len(stages) - 1 and any(e is None for _, e in ranges):
            return ReadExtraction(True, failure_reason="chained_ambiguous_partition")
        parsed_stages.append((_parse.norm_path(files[0], cwd), ranges))
    all_fixed = sum(e - s + 1 for _, rs in parsed_stages for s, e in rs if e is not None)
    last_eof = parsed_stages[-1][1][-1][1] is None
    if (not last_eof and len(line_items) != all_fixed) or (last_eof and len(line_items) < all_fixed):
        return ReadExtraction(True, failure_reason="chained_ambiguous_partition")
    reads_out: list[FileReadInfo] = []
    cursor = 0
    for fk, ranges in parsed_stages:
        if ranges[-1][1] is None:
            seg = line_items[cursor:]
            cursor = len(line_items)
        else:
            cnt = sum(e - s + 1 for s, e in ranges if e is not None)
            seg = line_items[cursor:cursor + cnt]
            cursor += cnt
        ri, aerr = _assign_sed_ranges(fk, ranges, seg, span_in_body, body_text)
        if aerr or ri is None:
            return ReadExtraction(True, failure_reason=aerr or "chained_ambiguous_partition")
        reads_out.append(ri)
    return ReadExtraction(True, reads_out)


def extract_file_reads(call: Any, raw: str, session_cwd: str) -> ReadExtraction:
    """Extract zero, one, or multiple unambiguous FileReadInfo objects + failure diagnostics."""
    if call.name == "Read":
        if call.error:
            return ReadExtraction(True, failure_reason="call_error")
        fp = call.args.get("file_path")
        if not isinstance(fp, str) or not fp.strip():
            return ReadExtraction(True, failure_reason="no_file_arg")
        fk = _parse.norm_path(fp, session_cwd)
        body, _ = _parse.strip_system_reminder(raw)
        offset_raw, limit_raw = call.args.get("offset"), call.args.get("limit")
        offset = int(offset_raw) if isinstance(offset_raw, (int, float)) and offset_raw > 0 else 1
        is_full = (offset_raw is None or offset <= 1) and limit_raw is None
        line_items = _line_spans_of(body, 0)
        num = _parse_numbered_lines(line_items, _READ_NUMBERED_RE)
        if num is not None:
            parsed, spans = num
        else:
            parsed = [(offset + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
            spans = [sp for _, sp in line_items]
        lr = (parsed[0][0], parsed[-1][0]) if parsed else None
        return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), is_full, lr, parsed, spans, False, None)])

    if call.name != "Bash":
        return ReadExtraction(False)
    cmd = call.args.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return ReadExtraction(False)
    base_cwd = call.args.get("workdir") if isinstance(call.args.get("workdir"), str) else session_cwd
    stages, cwd = _parse.resolve_stages_and_cwd(cmd, base_cwd or "")
    if not stages:
        return ReadExtraction(False)

    first = stages[0][1]
    prog = first[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if prog not in READ_COMMAND_FAMILIES:
        return ReadExtraction(False)
    if call.error:
        return ReadExtraction(True, failure_reason="call_error")

    body, nonzero, body_off, span_in_body = _parse.strip_codex_wrapper(raw)
    if nonzero:
        return ReadExtraction(True, failure_reason="nonzero_exit", nonzero_exit=True)
    body_text = body if span_in_body else None
    line_items = _line_spans_of(body, 0 if span_in_body else body_off)
    if prog == "gsed":
        prog = "sed"

    if len(stages) == 2 and stages[1][0] == "|":
        return _extract_pipe_read(first, stages[1][1], prog, cwd, line_items, span_in_body, body_text)
    if len(stages) >= 2 and all(sep in ("&&", ";") for sep, _ in stages[1:]):
        return _extract_chained_sed(stages, cwd, line_items, span_in_body, body_text)
    if len(stages) != 1:
        return ReadExtraction(True, failure_reason="unsupported_pipeline")

    if prog == "sed":
        ranges, files, err = _parse_sed_stage(first)
        if err or not ranges:
            return ReadExtraction(True, failure_reason=err or "sed_ambiguous_script")
        if not files:
            return ReadExtraction(True, failure_reason="no_file_arg")
        if len(files) > 1:
            return ReadExtraction(True, failure_reason="multi_file_ambiguous")
        fk = _parse.norm_path(files[0], cwd)
        ri, aerr = _assign_sed_ranges(fk, ranges, line_items, span_in_body, body_text)
        return ReadExtraction(True, [ri] if ri else [], failure_reason=aerr)

    if prog in ("cat", "nl"):
        files, redir = _extract_file_args(first[1:], frozenset({"-b", "-s", "-w", "-v", "-i"}))
        if redir:
            return ReadExtraction(True, failure_reason="stdout_redirect")
        if not files:
            return ReadExtraction(True, failure_reason="no_file_arg")
        if len(files) > 1:
            if prog == "cat":
                fks = [_parse.norm_path(f, cwd) for f in files]
                return ReadExtraction(
                    True,
                    multi_cat=MultiFileCatInfo(fks, [_parse.safe_ext(fk) for fk in fks], line_items, span_in_body, body_text),
                )
            return ReadExtraction(True, failure_reason="multi_file_ambiguous")
        fk = _parse.norm_path(files[0], cwd)
        numbered = prog == "nl" or any(a == "-n" or (a.startswith("-") and not a.startswith("--") and "n" in a[1:]) for a in first[1:])
        num = _parse_numbered_lines(line_items, _NL_NUMBERED_RE) if numbered else None
        if num is not None:
            parsed, spans = num
        else:
            parsed = [(1 + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
            spans = [sp for _, sp in line_items]
        lr = (parsed[0][0], parsed[-1][0]) if parsed else None
        return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), True, lr, parsed, spans, span_in_body, body_text)])

    if prog == "head":
        if any(a == "-c" or a.startswith("--bytes") for a in first[1:]):
            return ReadExtraction(True, failure_reason="unsupported_reader")
        files, redir = _extract_file_args(first[1:], frozenset({"-n", "-c", "--lines", "--bytes"}))
        if redir:
            return ReadExtraction(True, failure_reason="stdout_redirect")
        if not files:
            return ReadExtraction(True, failure_reason="no_file_arg")
        if len(files) > 1:
            split_reads = _split_multi_headers(line_items, cwd, 1, span_in_body, body_text)
            return ReadExtraction(True, split_reads) if split_reads else ReadExtraction(True, failure_reason="multi_file_ambiguous")
        fk = _parse.norm_path(files[0], cwd)
        parsed = [(1 + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
        spans = [sp for _, sp in line_items]
        lr = (parsed[0][0], parsed[-1][0]) if parsed else None
        return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), False, lr, parsed, spans, span_in_body, body_text)])

    if prog == "tail":
        files, redir = _extract_file_args(first[1:], frozenset({"-n", "-c", "--lines", "--bytes"}))
        if redir:
            return ReadExtraction(True, failure_reason="stdout_redirect")
        if not files:
            return ReadExtraction(True, failure_reason="no_file_arg")
        start_plus = _parse_tail_plus_start(first[1:])
        if start_plus is None:
            return ReadExtraction(True, failure_reason="tail_from_eof_unknown_line")
        if len(files) > 1:
            split_reads = _split_multi_headers(line_items, cwd, start_plus, span_in_body, body_text)
            return ReadExtraction(True, split_reads) if split_reads else ReadExtraction(True, failure_reason="multi_file_ambiguous")
        fk = _parse.norm_path(files[0], cwd)
        parsed = [(start_plus + idx, ln, ln) for idx, (ln, _) in enumerate(line_items)]
        spans = [sp for _, sp in line_items]
        lr = (parsed[0][0], parsed[-1][0]) if parsed else None
        return ReadExtraction(True, [FileReadInfo(fk, _parse.safe_ext(fk), False, lr, parsed, spans, span_in_body, body_text)])

    return ReadExtraction(True, failure_reason="unsupported_reader")


def extract_file_read(call: Any, raw: str, session_cwd: str) -> Optional[FileReadInfo]:
    ex = extract_file_reads(call, raw, session_cwd)
    return ex.reads[0] if len(ex.reads) == 1 else None
