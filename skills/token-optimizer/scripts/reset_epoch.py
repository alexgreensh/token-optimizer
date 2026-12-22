"""Context-reset epoch guard shared by session_store and read_cache (U2).

A writer that judged a Read BEFORE a context reset (/clear, compaction, or the
subagent-ledger clear) but commits its ``file_reads`` upsert AFTER the reset's
transaction would resurrect a row claiming a file is in context when the model
no longer holds it. ``reset_context_state`` / ``clear_file_entries`` bump
``session_meta.reset_epoch`` inside their own transaction; guarded writers pass
the epoch they snapshotted and the check-and-insert runs in one IMMEDIATE
transaction. Kept in its own module so the already-over-limit session_store.py
and read_cache.py do not grow (scripts/check_file_size.py).
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Optional

from _measure import session_store_spool
from path_privacy import safe_path


_LAST_HEAL_EPOCH = 0


def _parse_valid_epoch(raw: Any) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            val = int(text)
            if val >= 0 and str(val) == text:
                return val
    return None


def bump_reset_epoch(conn) -> None:
    """Increment the reset epoch inside the caller's open transaction.

    If ``session_meta.reset_epoch`` was corrupted to a non-integer string, heal
    to a strictly higher monotonic floor (never back down to '1') so a stale
    pre-corruption writer cannot suffer an ABA collision (D10).
    """
    global _LAST_HEAL_EPOCH
    row = conn.execute(
        "SELECT value FROM session_meta WHERE key = 'reset_epoch'"
    ).fetchone()
    if row is None:
        next_epoch = 1
    else:
        parsed = _parse_valid_epoch(row[0])
        if parsed is not None:
            next_epoch = parsed + 1
        else:
            floor = max(time.time_ns(), _LAST_HEAL_EPOCH + 1, 1_000_000_000)
            _LAST_HEAL_EPOCH = floor
            next_epoch = floor
    conn.execute(
        "INSERT INTO session_meta (key, value) VALUES ('reset_epoch', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(next_epoch),),
    )


def snapshot_reset_epoch(store: Any) -> Any:
    """Epoch to hand to guarded writes, or an invalid sentinel on failure.

    Call AFTER any compaction scan that may itself reset the session. Never
    raises: a store that cannot report an epoch must not resurrect stale state.
    """
    try:
        return store.get_reset_epoch()
    except Exception:
        return "unavailable"


def _reset_replacement_state(entry: dict[str, Any]) -> None:
    entry["last_replacement_fingerprint"] = ""
    entry["last_replacement_type"] = ""
    entry["repeat_replacement_count"] = 0
    entry["consecutive_denials"] = 0
    entry["last_structure_reason"] = ""
    entry["last_structure_confidence"] = 0.0


class ResetEpochMixin:
    """SessionStore methods that read or honor the reset epoch.

    Requires SessionStore's connection, metadata and content cache.
    """

    def defer_context_reset(self, strict=False):
        """Each request owns a marker so a drainer cannot erase a newer reset."""
        directory = self.db_path.with_suffix(".resets")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        suffix = ".retry" if strict else ".pending"
        (directory / (os.urandom(16).hex() + suffix)).touch(mode=0o600, exist_ok=False)

    def apply_deferred_resets(self, *, guarded_write=False):
        """Fence new connections and writers that opened before a failed clear."""
        directory = self.db_path.with_suffix(".resets")
        if not directory.is_dir():
            return
        # Explicit synchronous callers have already been told the clear
        # failed. Preserve the old state for inspection until the next hook.
        hook = guarded_write or self._busy_timeout_ms == 0
        suffixes = (".pending", ".retry") if hook else (".pending",)
        markers = [p for p in directory.iterdir() if p.suffix in suffixes]
        if markers:
            self.reset_context_state()
            for path in markers:
                path.unlink(missing_ok=True)
        # Keep this directory. Removing it can strand a concurrent publisher
        # between mkdir and touch, losing a reset.
        return bool(markers)

    def _marker_reset_state(self) -> dict[str, Any]:
        try:
            import hook_state_markers
            return hook_state_markers.read_reset_state(self._store_dir.parent, self.session_id)
        except Exception:
            return {}

    def _marker_reset_generation(self) -> int:
        state = self._marker_reset_state()
        try:
            gen = int(state.get("gen", 0))
            return gen if gen >= 0 else 0
        except (ValueError, TypeError):
            return 0

    def _applied_marker_gen(self, conn=None, key: str = "marker_reset_applied") -> int:
        try:
            if conn is not None:
                row = conn.execute(
                    "SELECT value FROM session_meta WHERE key = ?",
                    (key,),
                ).fetchone()
                v = row[0] if row else None
            else:
                v = self.get_meta(key)
            return int(v) if v is not None else 0
        except (TypeError, ValueError):
            return 0

    def _marker_reset_pending(self) -> bool:
        mgen = self._marker_reset_generation()
        if mgen <= 0:
            return False
        if not self.db_path.exists():
            return True
        return mgen > self._applied_marker_gen()

    def _sync_marker_reset(self, conn=None) -> bool:
        """Apply any unapplied fast reset-generation marker to SQLite."""
        state = self._marker_reset_state()
        try:
            mgen = int(state.get("gen", 0))
        except (ValueError, TypeError):
            mgen = 0
        if mgen <= 0:
            return False
        try:
            ctx_gen = int(state.get("context_gen", 0))
        except (ValueError, TypeError):
            ctx_gen = 0
        own_tx = conn is None
        c = self._connect() if conn is None else conn
        try:
            if own_tx:
                c.execute("BEGIN IMMEDIATE")
            applied = self._applied_marker_gen(c, "marker_reset_applied")
            applied_ctx = self._applied_marker_gen(c, "marker_context_reset_applied")
            if mgen <= applied and ctx_gen <= applied_ctx:
                if own_tx:
                    c.rollback()
                return False
            row = c.execute(
                "SELECT value FROM session_meta WHERE key = 'reset_epoch'"
            ).fetchone()
            try:
                db_epoch = int(row[0]) if row and row[0] is not None else 0
            except (TypeError, ValueError):
                db_epoch = 0
            delta = max(0, mgen - applied)
            new_epoch = db_epoch + delta
            c.execute("DELETE FROM file_reads")
            if ctx_gen > applied_ctx:
                # Full context reset (/clear or compact): mirror SessionStore.reset_context_state()
                # verbatim so streaks, delta baselines, command outputs, hint serves,
                # and shadow/active read markers never survive /clear.
                c.execute("DELETE FROM cached_content")
                c.execute("DELETE FROM command_outputs")
                c.execute("DELETE FROM command_run_streaks")
                c.execute("DELETE FROM hint_serves")
                c.execute(
                    "DELETE FROM session_meta WHERE key GLOB 'shadow_fr:*' "
                    "OR key GLOB 'active_fr:*'"
                )
                c.execute(
                    "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('marker_context_reset_applied', ?)",
                    (str(ctx_gen),),
                )
            if delta > 0:
                c.execute(
                    "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('reset_epoch', ?)",
                    (str(new_epoch),),
                )
                c.execute(
                    "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('marker_reset_applied', ?)",
                    (str(mgen),),
                )
            if own_tx:
                c.commit()
            return True
        except Exception:
            if own_tx:
                try:
                    c.rollback()
                except Exception:
                    pass
            raise

    def get_reset_epoch(self) -> int:
        """Current context-reset epoch (0 before any reset). U2 race guard."""
        v = self.get_meta("reset_epoch")
        try:
            db_epoch = int(v) if v is not None else 0
        except (TypeError, ValueError):
            db_epoch = 0
        mgen = self._marker_reset_generation()
        if mgen > 0:
            applied = self._applied_marker_gen()
            if mgen > applied:
                return db_epoch + (mgen - applied)
        return db_epoch

    def upsert_file_entry(
        self,
        file_path: str,
        entry: dict[str, Any],
        expected_reset_epoch: Optional[int] = None,
        *,
        delta_content: Optional[str] = None,
    ) -> bool:
        """Record a file read; returns False when the write was dropped.

        When ``expected_reset_epoch`` is given, the write is conditional: if a
        context reset (/clear, compaction, subagent ledger clear) committed
        after the caller snapshotted the epoch at judgment time, the write is
        dropped instead of resurrecting a pre-clear ``file_reads`` row. A
        resurrected row would make the next Read of a file the model no longer
        holds be judged "unchanged and already in context" and denied or
        outline-served -- silent context loss (U2). The check and the insert
        run in one IMMEDIATE transaction so the reset cannot slip between them.
        ``None`` keeps the legacy unconditional write.

        ``entry["_refresh_content"]`` is the file after an edit. Its cached copy is
        replaced in the same commit, and also when the row itself is dropped.
        ``entry["_drop_content"]`` removes that copy in the same way.
        Edit records of the current firing join the commit too.
        """
        conn = self._connect()
        refresh_content = entry.pop("_refresh_content", None)
        drop_content = entry.pop("_drop_content", False)

        def dropped():
            conn.rollback()
            if refresh_content is not None and not cleared:
                self.upsert_cached_content(file_path, refresh_content, entry["content_hash"])
            if drop_content:
                self.delete_cached_content(file_path)
            return False

        if expected_reset_epoch is None:
            self._sync_marker_reset()
            if drop_content:
                conn.execute("DELETE FROM cached_content WHERE file_path = ?", (file_path,))
            self._insert_file_entry(conn, file_path, entry)
            conn.commit()
            return True
        try:
            cleared = self.apply_deferred_resets(guarded_write=True)
            conn.execute("BEGIN IMMEDIATE")
            self._sync_marker_reset(conn)
            row = conn.execute(
                "SELECT value FROM session_meta WHERE key = 'reset_epoch'"
            ).fetchone()
            # A corrupt stored epoch must DROP, never be normalized to 0:
            # "no reset since the corruption" and "a real reset landed, THEN the
            # value was corrupted" are indistinguishable from the value alone,
            # and normalizing to 0 would accept a stale epoch-0 writer in the
            # second case -- resurrecting the pre-reset row this guard exists
            # to drop. Dropping is fail-open (the read/edit proceeds; only the
            # ledger write is skipped), and the next reset bump CASTs the value
            # to a clean integer, re-engaging the guard. An unparseable
            # expected epoch drops too: a writer that cannot state its epoch
            # has no business writing conditionally.
            try:
                current = int(row[0]) if row and row[0] is not None else 0
                expected = int(expected_reset_epoch)
            except (TypeError, ValueError):
                return dropped()
            if current != expected:
                return dropped()
            # The epoch alone cannot distinguish two decisions in one context.
            # None expects absence. A fresh revision also detects delete/reinsert.
            if "revision" in entry or "_expected_pending" in entry:
                previous = conn.execute(
                    "SELECT revision, pending_read FROM file_reads WHERE file_path=?", (file_path,)
                ).fetchone()
                if (("revision" in entry and entry["revision"] != (previous[0] if previous else None))
                        or ("_expected_pending" in entry and
                            (not previous or previous[1] != entry["_expected_pending"]))):
                    return dropped()
            if delta_content is not None:
                # Reserve the new baseline and uncovered ledger row together.
                # This leaves the other existing transaction for confirmation.
                digest = entry["content_hash"]
                self.upsert_cached_content(file_path, delta_content, digest, commit=False)
                cached = self.get_cached_content(file_path)
                if not cached or cached.get("content_hash") != digest:
                    conn.rollback()
                    return False
            if refresh_content is not None:
                self.upsert_cached_content(file_path, refresh_content, entry["content_hash"], commit=False)
                # Over the size cap nothing was stored. Drop the old copy, or a
                # later delta would be made against the file before the edit.
                cached = self.get_cached_content(file_path)
                if not cached or cached.get("content_hash") != entry["content_hash"]:
                    entry["content_hash"] = None
                    conn.execute("DELETE FROM cached_content WHERE file_path = ?", (file_path,))
            if drop_content:
                conn.execute("DELETE FROM cached_content WHERE file_path = ?", (file_path,))
            self._insert_file_entry(conn, file_path, entry)
            events = session_store_spool.apply_firing(self, conn)
            conn.commit()
            session_store_spool.settle_firing(events)
            # A clear that lost to BEGIN IMMEDIATE can publish a marker while
            # we hold the writer. Check after releasing it, including resets
            # already drained by another connection.
            if self.apply_deferred_resets(guarded_write=True):
                return False
            return self.get_reset_epoch() == expected
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    def _insert_file_entry(self, conn, file_path: str, entry: dict[str, Any]) -> None:
        ranges_json = json.dumps(entry.get("ranges_seen", []))
        revision = os.urandom(16).hex()
        # One receipt per substitution, even when an edit invalidates all
        # outstanding attempts. Older pending rows use their current revision.
        recovery_id = ""
        if entry.get("recovery") or entry.get("delta_debit_tokens"):
            recovery_id = entry.get("recovery_id") or entry.get("revision") or revision
        conn.execute(
            """INSERT INTO file_reads
               (file_path, mtime_ns, size_bytes, ranges_seen, tokens_est,
                read_count, content_hash, last_access,
                last_replacement_fingerprint, last_replacement_type,
                repeat_replacement_count, last_structure_reason,
                last_structure_confidence, last_tool_use_id, delta_debit_tokens,
                consecutive_denials, pending_read, recovery, recovery_id, revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(file_path) DO UPDATE SET
                 mtime_ns=excluded.mtime_ns,
                 size_bytes=excluded.size_bytes,
                 ranges_seen=excluded.ranges_seen,
                 tokens_est=excluded.tokens_est,
                 read_count=excluded.read_count,
                 content_hash=excluded.content_hash,
                 last_access=excluded.last_access,
                 last_replacement_fingerprint=excluded.last_replacement_fingerprint,
                 last_replacement_type=excluded.last_replacement_type,
                 repeat_replacement_count=excluded.repeat_replacement_count,
                 last_structure_reason=excluded.last_structure_reason,
                 last_structure_confidence=excluded.last_structure_confidence,
                 last_tool_use_id=excluded.last_tool_use_id,
                 delta_debit_tokens=excluded.delta_debit_tokens,
                 consecutive_denials=excluded.consecutive_denials,
                 pending_read=excluded.pending_read,
                 recovery=excluded.recovery,
                 recovery_id=excluded.recovery_id,
                 revision=excluded.revision
            """,
            (
                file_path,
                int(entry.get("mtime_ns", 0)),
                int(entry.get("size_bytes", 0)),
                ranges_json,
                int(entry.get("tokens_est", 0)),
                int(entry.get("read_count", 1)),
                entry.get("content_hash"),
                float(entry.get("last_access", time.time())),
                entry.get("last_replacement_fingerprint", ""),
                entry.get("last_replacement_type", ""),
                int(entry.get("repeat_replacement_count", 0)),
                entry.get("last_structure_reason", ""),
                float(entry.get("last_structure_confidence", 0.0)),
                entry.get("last_tool_use_id", ""),
                int(entry.get("delta_debit_tokens", 0) or 0),
                int(entry.get("consecutive_denials", 0) or 0),
                entry.get("pending_read", ""),
                entry.get("recovery", ""),
                recovery_id,
                revision,
            ),
        )
        # A first-read preview makes a second guarded write on the same entry.
        entry["revision"] = revision
        entry["recovery_id"] = recovery_id


def refresh_message(file_path: str, written: Any) -> str:
    """Stderr line for a post-edit cache refresh, truthful about the guarded write.

    ``upsert_file_entry`` returns False only when the reset-epoch guard dropped
    the write: a context reset committed after the snapshot, or the stored or
    expected epoch was unreadable. Both mean the ledger row was NOT refreshed.
    Any other value (True, or None from a legacy store) keeps the old wording.
    """
    if written is False:
        return (f"[Read Cache] Refresh skipped (reset-epoch guard dropped the write: "
                f"context reset or unreadable epoch since the edit): {safe_path(file_path)}")
    return f"[Read Cache] Refreshed after edit: {safe_path(file_path)}"
