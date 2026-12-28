"""Compact-checkpoint capture and bounded restore reads for the Cursor bridge.

Split out of cursor_hook_bridge.py under the repo's 1,000-line file-size
ratchet (scripts/check_file_size.py). The Cursor home is RESOLVED BY THE
BRIDGE's same-name wrappers and injected, so tests monkeypatching
cursor_hook_bridge.cursor_home keep working. Confinement and byte budgets are
unchanged: only resolved paths under <cursor_home>/token-optimizer are read,
leaf symlinks refused, and the restore payload stays within its byte budget.
"""

from __future__ import annotations

import sys
import os
import time
from pathlib import Path

_RESTORE_MAX_BYTES = 16_384        # restore-context files above this are ignored
_COMPACT_RESTORE_MAX_BYTES = 8_000  # restore payload cap (bounded inject)


def _import_measure_via_locator(locate_measure_py):
    """Resolve ``import measure`` for an installed bridge (no copied measure).

    The payload deliberately ships no measure.py (a plugin-dir copy is never
    refreshed, so it would drift from the checkout); the installer-written
    one-line locator names the canonical measure.py. Appending its validated
    parent dir lets the normal import machinery load measure + its _measure
    package from that single source of truth, registering sys.modules
    ['measure'] so the provider facade resolves. Trust boundary is unchanged:
    _locate_measure_py already gates the fire-and-forget rollup/dashboard
    spawns of the same file - a crafted locator could already execute code as
    the user. Fail-open: any error returns None and the capture degrades to
    numbers-only recording.
    """
    try:
        try:
            import measure
            return measure
        except ImportError:
            pass
        if locate_measure_py is None:
            return None
        located = locate_measure_py()
        if located is None:
            return None
        parent = str(Path(located).parent)
        if parent not in sys.path:
            sys.path.append(parent)  # append: payload modules keep precedence
        import measure
        return measure
    except Exception:
        return None


def _capture_compact_checkpoint(fields, home, locate_measure_py=None):
    """U3: translate the Cursor disk transcript and capture a checkpoint.

    Returns the checkpoint path (str) or None. Uses the U1 adapter's
    bundle-proven schema translation and compact_capture's trusted internal
    path; the translated temp file is always removed. Imported ``measure``
    resolves CHECKPOINT_DIR under the Cursor runtime home (CURSOR_VERSION is
    exported to every Cursor hook process), so checkpoint state never lands
    in Claude's ledger. Fail-open: any error returns None and preCompact
    degrades to today's numbers-only recording.
    """
    transcript_path = fields.get("transcript_path")
    sid = fields.get("conversation_id") or ""
    if not transcript_path or not sid:
        return None
    # Lean incremental measure-free checkpoint capture (Speed Step 10/11).
    if home is not None and "measure" not in sys.modules and os.environ.get("TOKEN_OPTIMIZER_LEGACY_CHECKPOINT", "") != "1":
        try:
            import hook_checkpoint_fast
            old_cursor_home = os.environ.get("TOKEN_OPTIMIZER_CURSOR_HOME")
            old_snap = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR")
            os.environ["TOKEN_OPTIMIZER_CURSOR_HOME"] = str(home)
            os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(home / "token-optimizer" / "snapshot")
            try:
                fast_cp = hook_checkpoint_fast.capture_checkpoint_fast(
                    session_id=sid,
                    transcript_path=str(transcript_path),
                    trigger=fields.get("trigger") or "precompact",
                    cwd=fields.get("cwd") or "",
                    runtime="cursor",
                    emit_redaction_warning=False,
                )
                return fast_cp
            finally:
                if old_cursor_home is None:
                    os.environ.pop("TOKEN_OPTIMIZER_CURSOR_HOME", None)
                else:
                    os.environ["TOKEN_OPTIMIZER_CURSOR_HOME"] = old_cursor_home
                if old_snap is None:
                    os.environ.pop("TOKEN_OPTIMIZER_SNAPSHOT_DIR", None)
                else:
                    os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = old_snap
        except ImportError:
            pass
        except Exception:
            return None
    translated = None
    try:
        import cursor_transcript
        from cursor_thrash import _restore_env, _set_env

        if home is None:
            return None
        translated = cursor_transcript.translate_transcript(
            transcript_path, home, sid
        )
        if translated is None:
            return None
        old_snapshot = _set_env(
            "TOKEN_OPTIMIZER_SNAPSHOT_DIR",
            str(home / "token-optimizer" / "snapshot"),
        )
        try:
            measure = _import_measure_via_locator(locate_measure_py)
            if measure is None:
                return None

            fill_pct = fields.get("context_usage_percent")
            try:
                fill_pct = float(fill_pct) if fill_pct is not None else None
            except (TypeError, ValueError):
                fill_pct = None
            old_dir, old_log = measure.CHECKPOINT_DIR, measure.CHECKPOINT_EVENT_LOG
            measure.CHECKPOINT_DIR = home / "token-optimizer" / "checkpoints"
            measure.CHECKPOINT_EVENT_LOG = home / "token-optimizer" / "checkpoint-events.jsonl"
            try:
                checkpoint = measure.compact_capture(
                    session_id=sid,
                    trigger=fields.get("trigger") or "precompact",
                    cwd=fields.get("cwd") or None,
                    fill_pct=fill_pct,
                    _trusted_transcript=translated,
                )
            finally:
                measure.CHECKPOINT_DIR, measure.CHECKPOINT_EVENT_LOG = old_dir, old_log
        finally:
            _restore_env("TOKEN_OPTIMIZER_SNAPSHOT_DIR", old_snapshot)
        return str(checkpoint) if checkpoint else None
    except Exception:
        return None
    finally:
        if translated is not None:
            try:
                translated.unlink()
            except OSError:
                pass


def _redact(text):
    """Credential-redacted ``text``, or None (fail closed: no redactor, no text).

    Restore reads cover files written by older versions too, so the whole body
    is redacted here, BEFORE any cut (a cut secret no longer matches its pattern).
    """
    try:
        from credential_patterns import redact_credentials
        redacted = redact_credentials(text)
        return redacted if isinstance(redacted, str) else None
    except Exception:
        return None


def _read_checkpoint_bounded(path_str, home):
    """Read a checkpoint for restore injection, byte-bounded. Never raises.

    The tally is forgeable local state: only paths that resolve under our own
    data dir (<cursor_home>/token-optimizer) may be read into model context.
    resolve() collapses parent-directory symlink escapes; the leaf symlink
    check above covers the file itself (G1).
    """
    try:
        path = Path(path_str)
        if not path.is_file() or path.is_symlink():
            return None
        if home is None:
            return None
        root = (home / "token-optimizer").resolve()
        resolved = path.resolve()
        if resolved != root and root not in resolved.parents:
            return None
        if resolved.stat().st_size > _RESTORE_MAX_BYTES:
            return None
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    body = _redact(text.strip())  # input already bounded to 16 KB above
    if not body:
        return None
    prefix = (
        "Token Optimizer checkpoint captured before compaction "
        "(restore after context rebuild):\n\n"
    )
    marker = "\n\n[truncated: checkpoint exceeds restore budget]"
    # The 8KB contract bounds the WHOLE emitted string (prefix + body +
    # marker) in UTF-8 bytes; cut encoded bytes so multibyte checkpoints
    # cannot inflate the inject (a character cut misses by up to ~4x).
    body_budget = _COMPACT_RESTORE_MAX_BYTES - len(prefix.encode("utf-8"))
    if len(body.encode("utf-8", "replace")) > body_budget:
        cut = body.encode("utf-8", "replace")[
            : body_budget - len(marker.encode("utf-8"))
        ].decode("utf-8", errors="ignore")
        body = cut + marker
    return prefix + body


_RESTORE_MAX_AGE = 7 * 24 * 3600


def normalize_workspace(root):
    return os.path.normcase(os.path.realpath(os.path.normpath(root)))


def restore_for_workspace(fields, root, to_dir, sessions_dir, load_tally, active_seconds):
    """Inject recent workspace continuity unless a recent sibling is active."""
    if to_dir is None or not root:
        return None
    root = normalize_workspace(root)
    now = time.time()
    own_id = fields.get("conversation_id") or ""
    try:
        if sessions_dir is not None:
            for path in sessions_dir.glob("*.json"):
                try:
                    if now - path.stat().st_mtime >= active_seconds:
                        continue
                except OSError:
                    continue
                tally = load_tally(path)
                if not tally or tally.get("final") or (own_id and tally.get("conversation_id") == own_id):
                    continue
                roots = tally.get("workspace_roots")
                sibling_root = roots[0] if isinstance(roots, list) and roots else tally.get("cwd")
                try:
                    if sibling_root and normalize_workspace(str(sibling_root)) == root and now - float(tally.get("updated_at") or 0) < active_seconds:
                        return None
                except (TypeError, ValueError):
                    continue
        if not (to_dir / "restore-context").is_dir():
            return None
        import hashlib
        digest = hashlib.sha1(root.encode("utf-8", "replace")).hexdigest()
        path = to_dir / "restore-context" / (digest + ".md")
        if (path.is_symlink() or path.parent.is_symlink()
                or to_dir.resolve() not in path.resolve().parents
                or path.stat().st_size > _RESTORE_MAX_BYTES):
            return None
        stamp, text = path.read_text(encoding="utf-8").split("\n", 1)
        if not stamp.startswith("<!-- source-end: ") or not stamp.endswith(" -->"):
            return None
        ended = float(stamp[len("<!-- source-end: "):-4])
        if not 0 <= now - ended <= _RESTORE_MAX_AGE:
            return None
        return _redact(text.strip()) or None
    except (OSError, ValueError, OverflowError):
        return None
