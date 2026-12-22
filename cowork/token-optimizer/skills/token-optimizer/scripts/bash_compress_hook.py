#!/usr/bin/env python3
"""Token Optimizer v5.12: PostToolUse Bash Compression Hook.

Compresses Bash tool output AFTER execution via Claude Code's
``updatedToolOutput`` mechanism. Handles eligible simple commands and
pipelines after execution, without rewriting or approving the original call.

Architecture:
  CC runs Bash tool → PostToolUse fires → this hook receives tool_response
  → pipeline_analyzer checks read-only eligibility → bash_compress.compress()
  compresses stdout → archive raw original → attach archive pointer →
  enforce the baseline-size invariant → updatedToolOutput replaces what
  Claude sees.

The legacy PreToolUse bash_hook.py entry point is silent and is not registered.
PostToolUse compression covers read-only simple commands and supported pipelines,
including commands with pipes, &&, ||, ;, redirections, heredocs, and substitutions.

Safety:
  - Fail-open: any exception → exit 0 with no output → Claude sees raw result
  - Read-only only: pipeline_analyzer rejects any side-effecting stage
  - No double-execution: command already ran; we only compress captured output
  - Token preservation: credential scan runs BEFORE compression
  - Raw output archived: the full stdout is stored with a retrievable key;
    the compressed output carries an expand pointer.
  - Baseline-size invariant: _enforce_baseline_invariant runs so the compressed
    preview never exceeds what Claude Code would show as baseline.
  - Error-on-stdout guard: _ERROR_STDERR_PATTERNS checked against stdout
    when stderr was redirected (2>&1), so compressed output never swallows
    error lines that appear on stdout.
  - Exit behavior: no output = pass through; JSON output = compress

Hook config (hooks/hooks.json):
  PostToolUse matcher "Bash" → bash_compress_hook.py --quiet
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path


# Read status without consuming any part of a string response. A leading
# "Exit code 0" and all whitespace belong to the recoverable output too.
_EXIT_CODE_RESPONSE_RE = re.compile(r"^(?:Error: )?Exit code (\d+)\b")

# Claude Code omits agent_id for the main context. Keep that context on the
# historical session-only store id while giving every explicit agent its own
# store. This sentinel is process-local plumbing, never persisted as an id.
_MAIN_AGENT_SENTINEL = "__main_agent__"
_DEDUP_AGENT_ENV = "TOKEN_OPTIMIZER_DEDUP_AGENT_ID"
# Window for recognising a twin hook that predates last_tool_use_id (see
# _crossturn_dedup). Two processes for one call land well inside it.
_LEGACY_TWIN_SECONDS = 2.0


def _pending_redaction_warning() -> str | None:
    """One-time user-facing warning that custom redaction is inactive.

    Populated only when a configured pattern file failed to load; folds into
    the hook's own JSON envelope as ``systemMessage`` so the user sees it
    instead of only a stderr line."""
    try:
        from credential_patterns import pop_redaction_warning
        return pop_redaction_warning()
    except Exception:
        return None


def main() -> None:
    """Read PostToolUse hook input, compress Bash stdout if eligible."""
    try:
        from hook_io import read_stdin_hook_input
        payload = read_stdin_hook_input(max_bytes=5_242_880)  # 5MB
        if not payload:
            return
    except (json.JSONDecodeError, OSError, ImportError):
        return  # Bad input, exit silently

    # CC delivers the session id in the PostToolUse payload, not the env. Thread
    # it into CLAUDE_SESSION_ID so the archive key, cross-turn dedup, and the
    # savings log (all of which read the env) attribute to the real session
    # instead of "". Empty session_id priced every event oneshot-only, dropping
    # its reread annuity (current-week-undercount). Scoped to this hook run:
    # the finally below removes it again so in-process callers never observe a
    # mutated parent environment.
    _sid = str(payload.get("session_id", "") or "")
    _previous_sid = os.environ.get("CLAUDE_SESSION_ID")
    _injected = bool(_sid) and _sid != _previous_sid
    if _injected:
        os.environ["CLAUDE_SESSION_ID"] = _sid
    # Payload identity is authoritative for this invocation. A hook process may
    # be reused or nested with a stale value in its environment, so always
    # override it for the call, then restore the exact prior state. A supplied
    # agent_id is an OPAQUE identity: strip is consulted ONLY to decide
    # emptiness, never to normalize. A whitespace-only agent_id is not a real
    # identity, so it falls back to the main-agent sentinel and a host that
    # sends "  " cannot silently fork the main agent off its own dedup/streak
    # history. A non-empty id is carried through UN-stripped, so " agent-A " and
    # "agent-A" stay distinct stores (no accidental merge of two supplied ids).
    _raw_agent_id = str(payload.get("agent_id", "") or "")
    _agent_context = _raw_agent_id if _raw_agent_id.strip() else _MAIN_AGENT_SENTINEL
    _agent_was_present = _DEDUP_AGENT_ENV in os.environ
    _previous_agent_context = os.environ.get(_DEDUP_AGENT_ENV)
    os.environ[_DEDUP_AGENT_ENV] = _agent_context
    _call["payload"] = payload
    try:
        _run(payload)
    finally:
        _call.clear()
        if _agent_was_present:
            # os.environ values are always strings when the key is present, so
            # the restore is unconditional (the prior value may be "" but never
            # None here).
            os.environ[_DEDUP_AGENT_ENV] = _previous_agent_context
        else:
            os.environ.pop(_DEDUP_AGENT_ENV, None)
        if _injected:
            if _previous_sid is None:
                os.environ.pop("CLAUDE_SESSION_ID", None)
            else:
                os.environ["CLAUDE_SESSION_ID"] = _previous_sid


def _run(payload: dict) -> None:
    """Run the pipeline, then deliver a startup-error cut no compressor carried."""
    notices: list = []
    try:
        _pipeline(payload, notices)
    finally:
        for notice in notices:
            if notice.changed and notice.response.delivered is None:
                _emit_updated_tool_output(notice.stdout, notice.response)
            _call["whole"] = notice.original, notice.response.delivered or ""
            notice.finish(_log_event, payload)


def _pipeline(payload: dict, notices: list) -> None:
    tool_name = payload.get("tool_name", "")
    if tool_name != "Bash":
        return

    from recovery_output import is_recovery_output
    if is_recovery_output(tool_name, payload.get("tool_input", {})):
        return

    # Extract tool response across ALL host payload shapes so the thrash guard
    # records EVERY Bash run (not just the ones with a shape we recognize):
    #   - Claude Code PostToolUse: dict with stdout/stderr/exit_code
    #   - Claude Code PostToolUseFailure: ``error`` string "Exit code N\n..."
    #     (handled by the separate PostToolUseFailure path, not here)
    #   - Codex/Cowork PostToolUse: dict with exit_code, OR a plain string
    #     "Exit code N\n..." (no "Error: " prefix)
    #   - Any host: a plain string that does not match a failure prefix is a
    #     successful command's output (exit_code=0) -- do NOT return early,
    #     or the thrash guard never records it.
    tool_response = payload.get("tool_response", {})
    exit_code: int | None = None
    if isinstance(tool_response, str):
        m = _EXIT_CODE_RESPONSE_RE.match(tool_response)
        if m is not None:
            exit_code = int(m.group(1))
        stdout = tool_response
        stderr = ""
    else:
        if not tool_response or not isinstance(tool_response, dict):
            return

        # Skip interrupted or image output
        if tool_response.get("interrupted", False):
            return
        if tool_response.get("isImage", False):
            return

        stdout = tool_response.get("stdout", "") or ""
        stderr = tool_response.get("stderr", "") or ""
        if any(tool_response.get(k) for k in ("is_error", "isError", "error", "cursor", "structuredContent", "binary")):
            return
        for key in ("exit_code", "exitCode", "returncode"):
            status = tool_response.get(key)
            if status is not None:
                try:
                    exit_code = int(status)
                except (TypeError, ValueError):
                    return
                if exit_code:
                    break

    # Get the command that was run
    tool_input = payload.get("tool_input", {})
    command = tool_input.get("command", "")
    if not command:
        return

    # Runtime thrash guard: record EVERY Bash run and, when the same command
    # has produced byte-identical output >= 3 times in a row, append a one-line
    # nudge. Nudge-only: the command already ran, nothing is denied, and any
    # material output change resets the streak inside thrash_guard.check().
    # Runs BEFORE every eligibility gate below because thrash is exactly the
    # small-output / failing-command case those gates skip, and before the
    # already-compressed marker check so PreToolUse-compressed repeats are
    # counted too. The nudge is saved and appended at whichever exit point
    # the compression pipeline reaches, so compression/dedup still runs on
    # nudge-firing runs (a large thrashing output is deduped, not skipped).
    _nudge = None
    _thrash_store_id = ""
    try:
        from thrash_guard import check as _thrash_check
        # Scope the thrash streak store by the SAME agent identity as the
        # cross-turn dedup path (issue #189). Without this, the streak store
        # keys on the bare session id, so a subagent gets a "ran N times this
        # session" nudge for runs the MAIN agent made, and the subagent's runs
        # bump the main agent's streak -- the exact cross-agent contamination
        # the dedup path was scoped to prevent. Pass the already-computed scoped
        # store id (a string, so no circular import back into this module). The
        # main/no-agent case resolves to the bare session id, so behavior there
        # is byte-identical to before.
        _thrash_store_id = _store_id()
        _nudge = _thrash_check(command, stdout, stderr=stderr,
                               exit_code=exit_code, store_id=_thrash_store_id)
    except Exception:
        pass  # Fail open: the raw output stands
    _call["nudge"] = _nudge

    # Control group (TOKEN_OPTIMIZER_HOLDOUT, default 0 = off, see holdout.py): a
    # control session replaces nothing and gets no nudge. What this hook would
    # have done is logged at the opportunity tier. With the variable unset this
    # is one environment lookup and no import.
    if _holdout_control():
        _shadow_bash(command, stdout, exit_code)
        if isinstance(stdout, str) and stdout[:1] == "/" and exit_code in (None, 0):
            from shell_noise import shadow
            shadow(command, tool_response, payload, _thrash_store_id)
        return

    # Keep the native response shape on every pass-through, especially
    # string failures whose prefix is not part of stdout.
    def _nudge_only():
        warning = _pending_redaction_warning()
        envelope = {}
        cut = bool(notices and notices[0].changed)
        if _nudge or cut:
            envelope["hookSpecificOutput"] = {"hookEventName": "PostToolUse"}
            if _nudge:
                envelope["hookSpecificOutput"]["additionalContext"] = _nudge
            if (isinstance(tool_response, dict) and exit_code in (None, 0)
                    and not payload.get("is_error") and not os.environ.get("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", "").strip()):
                envelope["hookSpecificOutput"]["updatedToolOutput"] = tool_response
                if hasattr(tool_response, "delivered"):
                    tool_response.delivered = stdout
        if warning:
            envelope["systemMessage"] = warning
        if envelope:
            print(json.dumps(envelope))

    if os.environ.get("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", "").strip():
        _nudge_only()
        return

    # Shell startup errors printed above the output: shown once per context, then
    # named in one line. The compressors below see the result without the repeat.
    if isinstance(stdout, str) and stdout[:1] == "/" and exit_code in (None, 0) and not payload.get("is_error"):
        from shell_noise import inspect
        _notice = inspect(command, tool_response, payload, _thrash_store_id)
        if _notice is not None:
            notices.append(_notice)
            tool_response, stdout = _notice.response, _notice.stdout
            payload = dict(payload, tool_response=tool_response)

    from visibility_rule import listing, protected, verified_delivery
    if not isinstance(stdout, str) or not isinstance(stderr, str) or protected(command, stdout):
        _nudge_only()
        return
    if exit_code not in (None, 0) or payload.get("is_error"):
        _record_coverage("error_or_short", "failed_command", "", stdout, 0)
        # A failed string may still contain long runs of identical progress
        # lines. Only fold exact runs and keep the entire status prefix.
        if isinstance(tool_response, str) and len(stdout) >= 100 and not payload.get("is_error"):
            from visibility_rule import fold_runs, archived_preview
            preview = fold_runs(tool_response)
            if preview:
                result = archived_preview(command, tool_response, preview, feature="build_output_compress",
                                          exit_code=exit_code, nudge=_nudge)
                if result:
                    _log_event(command, tool_response, _delivered(result, _nudge), feature="build_output_compress")
                    _emit_updated_tool_output(result, tool_response, nudge=_nudge, exit_code=exit_code)
                    return
        _nudge_only()
        return

    # Coverage funnel (counters only, no behaviour change): every result that
    # gets past the checks above ends in exactly one gate row. The closure
    # records the first gate reached and ignores later calls, so no exit path
    # can double count. Fail-open inside coverage_funnel.record().
    _cov_done: list = []

    def _cov(gate: str, reason: str = "", pattern: str = "", text: str = "",
             removed: int = 0) -> None:
        if _cov_done:
            return
        _cov_done.append(gate)
        _record_coverage(gate, reason, pattern, text, removed)

    # Too small to compress
    if not stdout or len(stdout) < 100:
        _cov("error_or_short", "short", text=stdout or "")
        if _nudge:
            _nudge_only()
        return

    # Detect if the output was ALREADY compressed by PreToolUse bash_hook.
    if "[Full result archived" in stdout or "[bash_compress]" in stdout:
        _cov("already_compressed", "marker", text=stdout)
        if _nudge:
            _nudge_only()
        return

    # Explicit output-limit guard (head -n, tail -n, sed -n) + Step 3 cat re-read.
    try:
        from pipe_file_compress import (
            FEATURE_BASH_REREAD, has_explicit_output_limit as _has_exp_lim,
            hook_try_cat_reread as _try_cat,
        )
        if _has_exp_lim(command):
            if _try_carry_shrink(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code, kinds=("file_read", "search_cmd", "log_noise"), allow_search_cap=False):
                return
            _cov("not_read_only", "explicit_limit", text=stdout)
            if _nudge:
                _nudge_only()
            return
        if "cat" in command:
            _cat_sid = _store_id()
            _is_cat, _cat_out = _try_cat(
                command, stdout, payload, _cat_sid, exit_code, stderr, nudge=_nudge
            )
            if _is_cat:
                if _cat_out is not None:
                    try:
                        from emit_safety_gate import gate_or_none as _emit_gate_none
                        _cat_out = _emit_gate_none(
                            stdout, _cat_out, feature=FEATURE_BASH_REREAD,
                            tool_name="Bash", command=command, exit_code=exit_code,
                            require_expand=True,
                        )
                    except Exception:
                        _cat_out = None
                if _cat_out is not None and verified_delivery(stdout, _cat_out, _nudge):
                    _log_event(command, stdout, _delivered(_cat_out, _nudge), feature=FEATURE_BASH_REREAD)
                    _cov("compressed", FEATURE_BASH_REREAD, "cat", stdout, _removed_tokens(stdout, _cat_out))
                    _emit_updated_tool_output(_cat_out, tool_response, nudge=_nudge)
                else:
                    if _try_carry_shrink(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code, kinds=("file_read",)):
                        return
                    _cov("not_read_only", "cat_file_read", text=stdout)
                    if _nudge:
                        _nudge_only()
                return
        # Never chop deliberate bare cat / cat-chain file reads even when cwd
        # is unavailable or the file path cannot be resolved on disk.
        from large_output_policy import is_deliberate_content_read as _is_delib_read
        if _is_delib_read(command):
            if _try_carry_shrink(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code, kinds=("file_read", "dup_block")):
                return
            _cov("not_read_only", "deliberate_read", text=stdout)
            if _nudge:
                _nudge_only()
            return
    except Exception:
        pass  # Fail open

    # A single renderer cannot safely separate output from multiple producers.
    try:
        from post_run_classify import unsafe_compound_output
        if unsafe_compound_output(command):
            if _try_carry_shrink(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code, kinds=("file_read", "search", "log_noise", "dup_block"), allow_search_cap=True, single_producer_only=True):
                return
            if _try_large_output_policy(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code):
                return
            _cov("not_read_only", "mixed_output", text=stdout)
            if _nudge:
                _nudge_only()
            return
    except Exception:
        return  # fail open on ambiguous output

    # Check pipeline read-only eligibility
    compress_command = command  # command used to pick a compressor
    _post_run_shadow = None  # effective command, shadow mode only
    try:
        from pipeline_analyzer import is_read_only_pipeline
        is_ro, reason = is_read_only_pipeline(command)
        if not is_ro:
            # W2: the command already ran, so a harmless prefix (`cd /p &&`,
            # `export X=1;`, `git -C /p`) should not hide it from the same
            # pattern-specific compressor its bare form gets. post_run_classify
            # returns that bare form, or None. Shadow mode only measures.
            try:
                from post_run_classify import mode as _prc_mode
                _prc = _prc_mode()
                if _prc != "off":
                    from post_run_classify import eligible_effective
                    _eff = eligible_effective(command)
                    if _eff is not None and _prc == "on":
                        is_ro, compress_command = True, _eff
                    elif _eff is not None:
                        _post_run_shadow = _eff
            except Exception:
                pass  # Fail open: the baseline path below runs unchanged
        if not is_ro:
            # Step 2: Safe read-only pipelines / harmless-prefix chains (pipe_compress).
            _prc_env = os.environ.get("TOKEN_OPTIMIZER_POST_RUN_CLASSIFY", "").strip().lower()
            if _prc_env not in ("0", "off", "false", "no", "shadow"):
                try:
                    from pipe_file_compress import FEATURE_PIPE_COMPRESS, classify_safe_pipeline, hook_try_pipe_compress
                    _pipe_cls = classify_safe_pipeline(command)
                    _pipe_is_search = bool(_pipe_cls and _pipe_cls[1] == "search_results")
                    if _pipe_cls is not None and not _stdout_has_error_patterns(stdout, is_search=_pipe_is_search):
                        _pr = hook_try_pipe_compress(command, stdout, exit_code, stderr, nudge=_nudge)
                        if _pr is not None and verified_delivery(stdout, _pr[0], _nudge):
                            _pipe_out, _clean_orig, _pipe_pat = _pr
                            _log_event(command, _clean_orig, _delivered(_pipe_out, _nudge), feature=FEATURE_PIPE_COMPRESS)
                            _cov("compressed", FEATURE_PIPE_COMPRESS, _pipe_pat, stdout, _removed_tokens(_clean_orig, _pipe_out))
                            _emit_updated_tool_output(_pipe_out, tool_response, nudge=_nudge)
                            return
                except Exception:
                    pass  # Fail open: fall through to build/raw
            # --- K1: build/test/run output compression (PostToolUse) ---
            # The command is not read-only, so the standard compression path
            # skips it. But build/test/run commands (gcc, pytest, cargo, npm,
            # make, ...) produce the bulk of agent tokens and are safe to
            # compress PostToolUse: the command already ran, we only compress
            # the captured stdout. Fail-open at every step.
            #
            # Performance guard: the line-count gate and the
            # command-string classify() must run BEFORE importing
            # build_output_compress, so small non-read-only commands (the
            # common case) pay no import cost. The gate mirrors
            # build_output_compress._MIN_COMPRESS_LINES without the import.
            if stdout and len(stdout.splitlines()) >= 25:
                try:
                    # Stage 1: command-string classification (no import needed
                    # for the check itself; classify() is a pure function that
                    # only uses shlex + a static dict).
                    from build_output_compress import classify as _build_classify
                    _is_build = _build_classify(command)
                    # Stage 2: shape fallback only if command didn't match and
                    # the output is large enough to justify the scan.
                    if not _is_build:
                        from build_output_compress import classify_by_shape as _build_shape
                        _is_build = _build_shape(stdout, command)
                    if _is_build:
                        _compressed_build = _try_build_output_compress(
                            command, stdout, exit_code=exit_code, nudge=_nudge)
                        if _compressed_build is not None:
                            _cov("compressed", "build_output", "build_output",
                                 stdout, _removed_tokens(stdout, _compressed_build))
                            _emit_updated_tool_output(
                                _compressed_build, tool_response, nudge=_nudge)
                            return
                except Exception:
                    pass  # Fail open: raw output stands
            if _try_carry_shrink(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code, kinds=("file_read", "search", "log_noise", "dup_block"), allow_search_cap=True):
                return
            if _try_large_output_policy(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code):
                return
            _cov("not_read_only", reason, text=stdout)
            if _post_run_shadow is not None:
                try:
                    from post_run_classify import shadow_measure
                    shadow_measure(command, _post_run_shadow, stdout, stderr,
                                   exit_code, _stdout_has_error_patterns)
                except Exception:
                    pass  # Shadow never changes what the model sees
            if _nudge:
                _nudge_only()
            return  # Not eligible, pass through raw
    except Exception:
        _cov("not_read_only", "analyzer-error", text=stdout)
        if _nudge:
            _nudge_only()
        return  # Fail open

    # Compression
    try:
        script_dir = str(Path(__file__).resolve().parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)

        from bash_compress import (
            compress,
            _looks_like_failure,
            _strip_ansi,
            _detect_pattern,
        )

        # --- check for failure (exit code or stderr patterns) ---
        if _looks_like_failure(exit_code, stderr):
            if _try_large_output_policy(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code):
                return
            _cov("error_or_short", "failed_command", text=stdout)
            if _nudge:
                _nudge_only()
            return  # Don't compress failure output

        # Clean ANSI escape codes before compression
        cleaned_stdout = _strip_ansi(stdout)

        # --- also scan stdout for error patterns ---
        # When stderr is redirected to stdout (2>&1), error lines appear
        # on stdout. For search commands, structured file:line:content hits of
        # literal "error" are ordinary search hits, not tool failures.
        _is_search_cmd = _detect_pattern(compress_command) == "search_results"
        if _stdout_has_error_patterns(cleaned_stdout, is_search=_is_search_cmd):
            if _try_large_output_policy(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code):
                return
            _cov("error_or_short", "error_words", text=stdout)
            if _nudge:
                _nudge_only()
            return  # Error on stdout: pass through raw

        # Run the standard compression pipeline
        compressed = compress(compress_command, stdout, returncode=exit_code, stderr=stderr)

        # Best single-output representation: the compressed preview when it
        # actually shrank the output by >=10%, else the raw output.
        from token_estimate import estimate_host_billed_tokens as _est
        orig_tokens = _est(cleaned_stdout)
        comp_helped = bool(compressed) and compressed not in (stdout, cleaned_stdout) and (
            orig_tokens == 0 or (1.0 - _est(compressed) / orig_tokens) >= 0.10)
        best = compressed if comp_helped else cleaned_stdout

        # Cross-turn / rerun dedupe removed per DECISION row 12.
        _log_feature = "bash_compress_pipeline"
        if comp_helped and "[Folded noisy matches:" in best:
            _log_feature = "bash_search_noise_fold"
        else:
            try:
                from command_compress_extra import feature_for_command as _extra_feat
                _log_feature = _extra_feat(compress_command, cleaned_stdout) or "bash_compress_pipeline"
            except Exception:
                pass

        if not comp_helped:
            if not listing(compress_command) and _try_carry_shrink(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code, kinds=("file_read", "search", "log_noise", "dup_block"), allow_search_cap=False):
                return
            if not listing(compress_command) and _try_large_output_policy(command, stdout, stderr, payload, _nudge, _cov, exit_code=exit_code):
                return
            _cov("under_10pct", "read_only", _detect_pattern(command), stdout)
            if _nudge:
                _nudge_only()
            return  # nothing shrank the output -> pass through raw
        compressed = best

        from visibility_rule import archived_preview
        compressed = archived_preview(command, stdout, compressed, feature=_log_feature,
                                      exit_code=exit_code, nudge=_nudge)
        if compressed is None:
            _cov("under_10pct", "read_only", _detect_pattern(command), stdout)
            if _nudge:
                _nudge_only()
            return

        # Log compression event to trends.db
        _log_event(command, cleaned_stdout, _delivered(compressed, _nudge), feature=_log_feature)
        _cov("compressed", "read_only", _detect_pattern(command),
             stdout, _removed_tokens(cleaned_stdout, compressed))

        # Emit updatedToolOutput to replace what Claude sees. The thrash nudge,
        # if present, goes out as additionalContext in the same envelope (every
        # host honors it), NOT appended to the compressed stdout, so Claude Code
        # users see the nudge exactly once and Codex/Cowork users see it too.
        _emit_updated_tool_output(compressed, tool_response, nudge=_nudge)

    except Exception:
        _cov("under_10pct", "hook_error", text=stdout)
        if _nudge:
            _nudge_only()
        return  # Fail open: any error → pass through raw


# C-3: pre-compiled combined error pattern regex. The old code iterated
# every line against all 13 patterns with no early termination: O(lines ×
# 13). Measured: 2.9s for 10K lines, 9.5s for 50K lines (clean output),
# exceeding the ~2s PostToolUse hook timeout. A single combined regex
# does one DFA pass per line instead of 13, and the early-exit below
# returns as soon as the density threshold is met.
_COMBINED_ERROR_RE = None


def _get_combined_error_re():
    """Lazily build the combined error pattern regex on first call."""
    global _COMBINED_ERROR_RE
    if _COMBINED_ERROR_RE is not None:
        return _COMBINED_ERROR_RE
    try:
        from bash_compress import _ERROR_STDERR_PATTERNS
        # Join all patterns into a single alternation. N-2: each pattern's
        # case sensitivity is preserved by wrapping only the originally
        # case-insensitive patterns in a scoped inline (?i:...) group. A
        # global re.I would silently upgrade the case-sensitive patterns
        # (\bFAILED\b,
        # \bTraceback\b) and made benign output containing lowercase
        # "failed"/"traceback" trip the error-density gate.
        parts = []
        for pat in _ERROR_STDERR_PATTERNS:
            if pat.flags & re.I:
                parts.append(f"(?i:{pat.pattern})")
            else:
                parts.append(f"(?:{pat.pattern})")
        _COMBINED_ERROR_RE = re.compile("|".join(parts))
    except Exception:
        _COMBINED_ERROR_RE = False  # sentinel: build failed
    return _COMBINED_ERROR_RE


def _stdout_has_error_patterns(stdout: str, *, is_search: bool = False) -> bool:
    """Check stdout for error patterns (covers 2>&1 redirect case).

    When ``is_search`` is True, structured ``file:line:content`` search matches
    are skipped so grepping for literal ``error`` does not disable compression.
    """
    if not stdout or len(stdout) < 500:
        return False
    try:
        try:
            from visibility_rule import is_search_match_line as _is_hit
        except Exception:
            _is_hit = None
        combined = _get_combined_error_re()
        lines = stdout.splitlines()
        total_lines = len(lines)
        threshold = total_lines * 0.10
        match_count = 0
        if not combined:
            from bash_compress import _ERROR_STDERR_PATTERNS
            for line in lines:
                if is_search and _is_hit is not None and _is_hit(line):
                    continue
                for pat in _ERROR_STDERR_PATTERNS:
                    if pat.search(line):
                        match_count += 1
                        break
            return match_count >= 3 and match_count > threshold
        for line in lines:
            if is_search and _is_hit is not None and _is_hit(line):
                continue
            if combined.search(line):
                match_count += 1
                if match_count >= 3 and match_count > threshold:
                    return True
        return match_count >= 3 and match_count > threshold
    except Exception:
        return False


def _store_id() -> str:
    """The store identity of the call being handled."""
    return _dedup_store_id(os.environ.get("CLAUDE_SESSION_ID", ""),
                           os.environ.get(_DEDUP_AGENT_ENV, _MAIN_AGENT_SENTINEL))


def _dedup_store_id(session_id: str, agent_id: str) -> str:
    """Return the storage identity for one model-visible conversation context.

    Main-agent calls retain the historical session id exactly. Explicit agents
    use a short digest so arbitrary host identifiers cannot create invalid or
    excessively long SQLite filenames. A supplied agent_id is an OPAQUE identity:
    strip is consulted ONLY to decide emptiness, never to normalize. A
    whitespace-only agent_id is not a real identity, so it falls back to the
    session-only id and a host that sends "  " cannot fork the main agent off its
    own history. A non-empty id is hashed exactly as received (un-stripped), so
    " agent-A ", "agent-A", and "agent-A " are three DISTINCT stores.
    """
    stripped = (agent_id or "").strip()
    if not stripped or agent_id == _MAIN_AGENT_SENTINEL:
        return session_id
    agent_digest = hashlib.sha256(
        agent_id.encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    return f"{session_id}-agent-{agent_digest}"


def _crossturn_dedup(command: str, output: str, tool_use_id: str = ""):
    """Removed per DECISION row 12 (rerun / cross-output dedupe cut)."""
    return None


def _holdout_control() -> bool:
    """True only when the holdout is on and this session is in the control arm."""
    try:
        if not os.environ.get("TOKEN_OPTIMIZER_HOLDOUT", "").strip():
            return False
        from holdout import is_control
        return is_control(os.environ.get("CLAUDE_SESSION_ID", ""))
    except Exception:
        return False


def _shadow_bash(command: str, stdout: str, exit_code: int | None) -> None:
    """Control arm: record what compression would have removed. Emits nothing,
    archives nothing, writes no coverage-funnel row. Fail-open."""
    try:
        from coverage_funnel import classify_result
        verdict = classify_result(command, stdout, is_error=bool(exit_code))
        if verdict["gate"] != "compressed":
            return
        from compression_log import log_compression_event
        from credential_patterns import redact_credentials as _redact
        log_compression_event(
            feature=("build_output_compress" if verdict["reason"] == "build_output"
                     else "bash_compress_pipeline"),
            session_id=os.environ.get("CLAUDE_SESSION_ID", ""),
            command_pattern=_redact(command)[:100],
            original_tokens=verdict["tokens"],
            compressed_tokens=max(0, verdict["tokens"] - verdict["removed"]),
            quality_preserved=True, verified=False, tier="opportunity",
            detail="holdout_control",
        )
    except Exception:
        pass


def _removed_tokens(original: str, compressed: str) -> int:
    """Tokens the compressed form saves, never negative. Fail-open to 0."""
    try:
        from coverage_funnel import tokens_of
        from bash_compress import _baseline_visible_chars
        return max(0, tokens_of(original[:_baseline_visible_chars(len(original))]) - tokens_of(compressed))
    except Exception:
        return 0


def _record_coverage(gate: str, reason: str, pattern: str, text: str,
                     removed: int) -> None:
    """Write one coverage-funnel counter row (see coverage_funnel). Never raises."""
    try:
        from coverage_funnel import record, tokens_of
        record(gate, reason, pattern or "", tokens_of(text), removed,
               os.environ.get("CLAUDE_SESSION_ID", ""))
    except Exception:
        pass


# The call being handled, so _log_event can note what has to show up in the transcript.
_call: dict = {}


def _delivered(stdout, nudge):
    """Count the separate additionalContext field exactly once."""
    return stdout + "\n" + nudge if nudge else stdout


def _log_event(command: str, original: str, compressed: str,
               feature: str = "bash_compress_pipeline",
               idempotency_key: str | None = None, detail: str | None = None) -> None:
    """Log a compression event to trends.db. Fail-open, never raises.

    ``feature`` distinguishes the plain pipeline path ("bash_compress_pipeline")
    from the session-stateful cross-turn dedup ("crossturn_dedup") so each shows
    in its own dashboard bucket. Both are headline-eligible categories.
    """
    try:
        from compression_log import log_compression_event
        from bash_compress import _baseline_visible_chars
        # C-2: command_pattern is persisted to trends.db's compression_events
        # table. Redact BEFORE truncating so an inline secret (Bearer token,
        # mysql -pPASSWORD, PGPASSWORD=... psql) never reaches disk in
        # cleartext. The dedup store path was redacted by PR #164 but this
        # adjacent path in the same main() flow was missed.
        from credential_patterns import redact_credentials as _redact
        session_id = os.environ.get("CLAUDE_SESSION_ID", "")
        nudge = _call.get("nudge")
        replaced = compressed[:-len(nudge) - 1] if nudge and compressed.endswith("\n" + nudge) else compressed
        log_compression_event(
            feature=feature,
            original_text=original[:_baseline_visible_chars(len(original))],
            compressed_text=compressed,
            session_id=session_id,
            command_pattern=_redact(command)[:100],
            quality_preserved=True,
            verified=True,
            tier="measured",
            idempotency_key=idempotency_key, detail=detail,
            # A cut of only the first lines logs those; the check needs the whole texts.
            delivery=(_call["payload"], *_call.get("whole", (original, replaced))) if _call.get("payload") else None,
        )
    except Exception:
        pass


def _try_build_output_compress(command: str, stdout: str, *, exit_code=None, nudge=None) -> str | None:
    """Compress build/test/run output and attach the archive pointer.

    Called from the not-read-only branch when classify() or classify_by_shape()
    says the output is build/test/run. Returns the compressed+archived output,
    or None to signal "pass through raw". Fail-open: any exception -> None.

    Mirrors the read-only compression path: strip ANSI, compress, archive the
    full original, attach the expand pointer, enforce the baseline invariant,
    log to trends.db with feature=build_output_compress.
    """
    try:
        script_dir = str(Path(__file__).resolve().parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)

        if exit_code not in (0, None):
            return None
        from bash_compress import _strip_ansi
        from build_output_compress import compress as _build_compress

        cleaned_stdout = _strip_ansi(stdout)
        compressed = _build_compress(command, cleaned_stdout)
        if not compressed or compressed == cleaned_stdout:
            return None
        from post_run_classify import echo_boundary_preserved
        if not echo_boundary_preserved(command, cleaned_stdout, compressed):
            return None

        # Check that compression actually helped by >= 10%
        from token_estimate import estimate_host_billed_tokens as _est
        orig_tokens = _est(cleaned_stdout)
        if orig_tokens > 0:
            comp_tokens = _est(compressed)
            if (1.0 - comp_tokens / orig_tokens) < 0.10:
                return None

        # Log to trends.db with the dedicated B2 feature when applicable, else build_output_compress
        _feature = "build_output_compress"
        try:
            from command_compress_extra import feature_for_command as _extra_feat
            _feature = _extra_feat(command, cleaned_stdout) or "build_output_compress"
        except Exception:
            pass
        from visibility_rule import archived_preview
        compressed = archived_preview(command, stdout, compressed, feature=_feature,
                                      exit_code=exit_code, nudge=nudge)
        if compressed is None:
            return None
        _log_event(command, cleaned_stdout, _delivered(compressed, nudge), feature=_feature)

        return compressed
    except Exception:
        return None


def _try_carry_shrink(command: str, stdout: str, stderr: str,
                      payload: dict, nudge: str | None, cov_fn, *,
                      exit_code: int | None = None,
                      kinds: tuple[str, ...] = ("file_read", "search"),
                      allow_search_cap: bool | None = None,
                      single_producer_only: bool = False) -> bool:
    """Reversible arrival-time shrink for top carried tool-result classes."""
    if os.environ.get("TOKEN_OPTIMIZER_CARRY_SHRINK", "1").strip().lower() in ("0", "off", "false", "no"):
        return False
    if exit_code not in (None, 0) or (stderr and stderr.strip()) or not stdout or len(stdout) < 1000:
        return False
    try:
        from carry_result_shrink import (
            FEATURE_FILE_READ, FEATURE_SEARCH,
            is_single_producer_command,
            try_carry_file_read_shrink, try_carry_search_shrink,
        )
        if single_producer_only and not is_single_producer_command(command):
            return False
        sid = _store_id()
        _tr = payload.get("tool_response") if isinstance(payload, dict) else {}
        for kind in kinds:
            if kind == "file_read":
                res = try_carry_file_read_shrink(command, stdout, payload, store_id=sid, exit_code=exit_code, nudge=nudge)
                feat = FEATURE_FILE_READ
            elif kind in ("search", "search_cmd"):
                if kind == "search_cmd":
                    from carry_result_shrink import is_search_command
                    if not is_search_command(command):
                        continue
                res = try_carry_search_shrink(command, stdout, payload, store_id=sid, exit_code=exit_code, nudge=nudge, allow_cap=allow_search_cap)
                feat = FEATURE_SEARCH
            elif kind == "log_noise":
                from carry_block_shrink import FEATURE_LOG_NOISE, try_carry_log_noise_shrink
                res = try_carry_log_noise_shrink(command, stdout, payload, exit_code=exit_code, nudge=nudge)
                feat = FEATURE_LOG_NOISE
            elif kind == "dup_block":
                from carry_block_shrink import FEATURE_DUP_BLOCK, try_carry_dup_block_shrink
                res = try_carry_dup_block_shrink(command, stdout, payload, store_id=sid, exit_code=exit_code, nudge=nudge)
                feat = FEATURE_DUP_BLOCK
            else:
                continue
            if res is not None:
                if kind == "log_noise":
                    from carry_result_shrink import forget_last
                    forget_last(sid)
                delivered, clean_orig = res
                tid = str(payload.get("tool_use_id") or "") if isinstance(payload, dict) else ""
                idem = f"carry:{sid}:{tid}:{feat}" if tid else None
                _log_event(command, clean_orig, _delivered(delivered, nudge), feature=feat, idempotency_key=idem,
                           detail=(re.findall(r"\bexpand ([A-Za-z0-9_][A-Za-z0-9_-]*)", delivered) or [None])[-1])
                cov_fn("compressed", feat, feat, stdout, _removed_tokens(clean_orig, delivered))
                _emit_updated_tool_output(delivered, _tr, nudge=nudge)
                return True
        return False
    except Exception:
        return False


def _try_large_output_policy(command: str, stdout: str, stderr: str,
                             payload: dict, nudge: str | None,
                             cov_fn, *, exit_code: int | None = None) -> bool:
    """Run large_output_policy after existing compressors (opt-in, default OFF).

    When TOKEN_OPTIMIZER_LARGE_OUTPUT != '1', returns False immediately without
    importing or inspecting stdout. When enabled ('1'), archives first, passes
    through the shared emit safety verifier (with exit_code), logs measured
    savings under large_output_policy, and emits updatedToolOutput.
    """
    if os.environ.get("TOKEN_OPTIMIZER_LARGE_OUTPUT", "").strip() != "1":
        return False
    if not stdout or len(stdout.encode("utf-8", errors="replace")) < 16384:
        return False
    try:
        from large_output_policy import FEATURE_NAME, handle_post_tool_use
        _tr = payload.get("tool_response") if isinstance(payload, dict) else {}
        _interrupted = bool(_tr.get("interrupted", False)) if isinstance(_tr, dict) else False
        compressed, cleaned_orig = handle_post_tool_use(
            command,
            stdout,
            session_id=os.environ.get("CLAUDE_SESSION_ID", ""),
            tool_use_id=str(payload.get("tool_use_id", "") or ""),
            exit_code=exit_code,
            stderr=stderr,
            interrupted=_interrupted,
            nudge=nudge,
            verify_delivery=True,
        )
        from visibility_rule import verified_delivery
        if compressed is None or not verified_delivery(stdout, compressed, nudge):
            return False
        from carry_result_shrink import forget_last
        forget_last(_store_id())
        _log_event(command, cleaned_orig, _delivered(compressed, nudge), feature=FEATURE_NAME)
        cov_fn("compressed", FEATURE_NAME, FEATURE_NAME, stdout,
               _removed_tokens(cleaned_orig, compressed))
        _emit_updated_tool_output(compressed, _tr, nudge=nudge)
        return True
    except Exception:
        return False


def _emit_updated_tool_output(stdout: str, original: dict | str,
                              nudge: str | None = None, *, exit_code: int | None = None) -> None:
    """Emit the PostToolUse updatedToolOutput envelope, with an optional nudge
    carried as additionalContext.

    The compression/replacement goes in ``updatedToolOutput`` (honored by Claude
    Code; ignored as an unrecognized field by Codex/Cowork, where long-output
    collapse is via ``archive_result`` archival instead). The nudge goes in
    ``additionalContext``, which every host honors, so burn/inline nudges reach
    the model on Claude Code AND Codex AND Cowork. The nudge is NOT duplicated
    inside ``updatedToolOutput``, so Claude Code users see it exactly once.

    ``TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT`` is checked in ``main()`` before
    any compression compute, so this function is only reached on hosts that
    honor ``updatedToolOutput`` (Claude Code) or on Codex-via-marketplace (which
    shares the byte-identical hooks.json and ignores the field harmlessly). The
    codex-install profile sets the env flag to skip the compression compute as a
    perf optimization; the nudge still goes out via ``additionalContext`` from
    the early-return path in ``main()``.
    """
    if isinstance(original, dict):
        updated = dict(original, stdout=stdout)
        if hasattr(original, "delivered"):
            original.delivered = stdout
    else:
        # The Bash replacement schema wraps string responses in stdout.
        # Carry the parsed failure status alongside the verbatim prefix.
        updated = {"stdout": stdout, "stderr": "", "interrupted": False, "isImage": False}
        if exit_code is not None:
            updated["exit_code"] = exit_code
    envelope: dict = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "updatedToolOutput": updated,
        }
    }
    if nudge:
        envelope["hookSpecificOutput"]["additionalContext"] = nudge
    # A broken custom pattern file keeps redacted writes out of every cache —
    # surface that once per file hash as a user-visible systemMessage.
    _redact_warn = _pending_redaction_warning()
    if _redact_warn:
        envelope["systemMessage"] = _redact_warn
    print(json.dumps(envelope))


if __name__ == "__main__":
    main()
