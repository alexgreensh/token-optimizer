"""Durable, idempotent queue for session intelligence events."""
import json
import os
import sqlite3
import sys
import time
from itertools import islice
from .lease_candidate_cleanup import owner_is_gone


def hint_epoch(store):
    """Read the reset generation without acquiring the schema writer lock."""
    if not store.db_path.exists():
        return 0
    try:
        from hook_state_markers import sqlite_file_uri
        conn = sqlite3.connect(sqlite_file_uri(store.db_path, "ro"), uri=True, timeout=0.025)
        try:
            row = conn.execute("SELECT value FROM session_meta WHERE key='reset_epoch'").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def enqueue_intel(store, tool_name, tool_use_id, summary, output_chars):
    enqueue(store, {"kind": "intel", "tool_name": tool_name,
                    "tool_use_id": tool_use_id, "summary": summary,
                    "output_chars": output_chars, "timestamp": time.time()})


def enqueue(store, data):
    try:
        _enqueue(store, data)
        if data.get("kind") == "hint_serves" and data.get("reset_epoch") is None:
            print("[Session Store] Hint tracking deferred: reset generation unavailable", file=sys.stderr)
    except OSError as exc:
        print("[Session Store] Tracking queue I/O failed: " + str(exc), file=sys.stderr)
        raise


def _enqueue(store, data):
    # The archive is already published. Its secondary search index can
    # survive a missed flush and must never hold up delivery of the pointer.
    # Only edits are read immediately by the repeat-command guard. Other
    # activity is consumed after drain_for_read by checkpoint/compaction,
    # or by the existing background collection worker.
    hook = bool(os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL"))
    activity = data.get("kind") == "activity"
    deferred = hook and activity and data.get("bucket") != "edit"
    urgent_edit = hook and (data.get("kind") == "file_edit" or (activity and data.get("bucket") == "edit"))
    index_only = (data.get("kind") == "tool_output" and data["values"][2] == "mcp"
                  and store._busy_timeout_ms == 0)
    directory = store._store_dir / (store.session_id + ".spool")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    event_id = os.urandom(16).hex()
    temporary = directory / (event_id + "." + str(os.getpid()) + ".writing")
    uncertain = data.get("kind") == "hint_serves" and data.get("reset_epoch") is None
    pending = directory / (event_id + (".deferred" if uncertain else ".pending"))
    data = dict(data, id=event_id)
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            if not index_only and not deferred:
                os.fsync(handle.fileno())
        os.replace(temporary, pending)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    if urgent_edit:
        try:
            import hook_state_markers
            snap = store._store_dir.parent
            hook_state_markers.publish_edit_marker(
                snap, store.session_id,
                str(data.get("file_path") or data.get("fingerprint") or ""),
                fingerprint=data.get("fingerprint"),
            )
        except Exception:
            pass
    if deferred or urgent_edit:
        # At the high-water mark always drain everything, including any
        # outstanding activity from an earlier busy database.
        with os.scandir(directory) as entries:
            count = sum(1 for _ in islice(entries, 32))
            below_limit = count < 32
        if deferred and below_limit:
            if count >= 8:
                try:
                    import hook_bg_queue
                    hook_bg_queue.ensure_worker(store._store_dir.parent)
                except Exception:
                    pass
            return
        urgent_edit = urgent_edit and below_limit
    try:
        conn = store._connect()
        drain(store, conn, limit=1 if index_only else 64, defer_activity=urgent_edit)
    except sqlite3.OperationalError as exc:
        store.close()
        if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
            raise


def _sweep_stranded_receipts(conn, directory, already_unlinked=()):
    """Delete receipts for already-unlinked events and any stranded receipts
    whose matching ``.pending`` file no longer exists."""
    to_delete = list(already_unlinked)
    seen = set(to_delete)
    try:
        rows = conn.execute("SELECT id FROM spool_receipts").fetchall()
    except sqlite3.OperationalError:
        rows = ()
    for (rid,) in rows:
        if rid not in seen and not (directory / (rid + ".pending")).exists():
            to_delete.append(rid)
            seen.add(rid)
    if not to_delete:
        return
    try:
        conn.executemany("DELETE FROM spool_receipts WHERE id = ?", [(eid,) for eid in to_delete])
        conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()


def drain(store, conn, limit=64, deadline=None, *, defer_activity=False):
    if conn.in_transaction:
        return
    directory = store._store_dir / (store.session_id + ".spool")
    if not directory.is_dir():
        return
    deadline = time.monotonic() + 0.1 if deadline is None else deadline
    paths = []
    with os.scandir(directory) as entries:
        for entry in entries:
            if len(paths) >= limit or (paths and time.monotonic() >= deadline):
                break
            if entry.name.endswith(".pending") and entry.is_file(follow_symlinks=False):
                paths.append(directory / entry.name)
    if not paths:
        _sweep_stranded_receipts(conn, directory)
        return
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS spool_receipts (id TEXT PRIMARY KEY)")
        conn.commit()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return
        raise
    unlinked_ids = []
    try:
        for idx, path in enumerate(paths):
            if idx > 0 and time.monotonic() >= deadline:
                break
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["id"] != path.stem:
                    continue
                # An edit must reach the repeat guard immediately. Don't pay
                # for a transaction per queued read on its way there. The
                # regular high-water, pre-capture and collector drains still
                # publish everything. Mode detection orders by timestamp.
                if defer_activity and data.get("kind") == "activity" and data.get("bucket") != "edit":
                    continue
                if data.get("kind") == "hint_serves" and data.get("reset_epoch") is None:
                    continue
                conn.execute("BEGIN IMMEDIATE")
                if not path.is_file():
                    conn.rollback()
                    continue
                receipt = conn.execute("INSERT OR IGNORE INTO spool_receipts (id) VALUES (?)", (data["id"],))
                if receipt.rowcount and data.get("kind", "intel") == "intel":
                    conn.execute(
                        "INSERT INTO context_intel_events (tool_name, tool_use_id, summary, output_chars, timestamp) "
                        "SELECT ?, ?, ?, ?, ? WHERE ? = '' OR NOT EXISTS "
                        "(SELECT 1 FROM context_intel_events WHERE tool_use_id = ?)",
                        (data["tool_name"], data["tool_use_id"], data["summary"],
                         data["output_chars"], data["timestamp"], data["tool_use_id"], data["tool_use_id"]),
                    )
                elif receipt.rowcount and data.get("kind") == "tool_output":
                    conn.execute(
                        "INSERT OR IGNORE INTO tool_outputs (tool_use_id, tool_name, tool_type, command_or_path, "
                        "output_hash, output_chars, output_tokens_est, compressed_preview, timestamp, source_file_path, "
                        "language, archived_from, output_text, truncated, index_truncated) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", data["values"])
                elif receipt.rowcount and data.get("kind") == "activity":
                    from activity_tracker import detect_mode, _WINDOW_SIZE, _PRUNE_THRESHOLD, _PRUNE_KEEP
                    conn.execute("INSERT INTO activity_log (tool_name, tool_bucket, has_error, timestamp) VALUES (?, ?, ?, ?)",
                                 (data["tool_name"], data["bucket"], data["has_error"], data["timestamp"]))
                    rows = conn.execute("SELECT tool_bucket, has_error FROM activity_log ORDER BY timestamp DESC, id DESC LIMIT ?", (_WINDOW_SIZE,)).fetchall()
                    if conn.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0] > _PRUNE_THRESHOLD:
                        conn.execute("DELETE FROM activity_log WHERE id NOT IN (SELECT id FROM activity_log ORDER BY timestamp DESC, id DESC LIMIT ?)", (_PRUNE_KEEP,))
                    mode = detect_mode([row[0] for row in rows], any(row[1] for row in rows))
                    conn.execute("INSERT OR REPLACE INTO session_meta (key, value) VALUES ('current_mode', ?)", (mode,))
                elif receipt.rowcount and data.get("kind") == "hint_serves":
                    row = conn.execute("SELECT value FROM session_meta WHERE key='reset_epoch'").fetchone()
                    current = int(row[0]) if row else 0
                    if current == data["reset_epoch"]:
                        conn.executemany(
                            "INSERT INTO hint_serves (file_path, served_at, credited) VALUES (?, ?, 0) "
                            "ON CONFLICT(file_path) DO NOTHING",
                            [(path, data["timestamp"]) for path in data["paths"]],
                        )
                elif receipt.rowcount and data.get("kind") == "file_edit":
                    conn.execute("INSERT OR REPLACE INTO session_meta (key, value) VALUES (?, '1')",
                                 ("checkpoint_edit:" + data["fingerprint"],))
                elif receipt.rowcount and data.get("kind") == "decisions":
                    from context_intel import _MAX_DECISIONS
                    row = conn.execute("SELECT value FROM session_meta WHERE key='session_decisions'").fetchone()
                    existing = json.loads(row[0]) if row and row[0] else []
                    if not isinstance(existing, list):
                        raise ValueError("invalid decision state")
                    for decision in data["decisions"]:
                        if decision not in existing and len(existing) < _MAX_DECISIONS:
                            existing.append(decision)
                    conn.execute("INSERT OR REPLACE INTO session_meta (key, value) VALUES ('session_decisions', ?)",
                                 (json.dumps(existing, ensure_ascii=False),))
                elif receipt.rowcount:
                    raise ValueError("unknown spool record")
                conn.commit()
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                unlinked_ids.append(data["id"])
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    break
                raise
            except (OSError, ValueError, KeyError, TypeError):
                conn.rollback()
    finally:
        # An exception outside the caught set (KeyboardInterrupt, IntegrityError,
        # ImportError) can leave an item's BEGIN IMMEDIATE open with its receipt
        # inserted. Roll it back first, or the sweep's commit would persist that
        # receipt and the next drain would unlink the event without recording it.
        if conn.in_transaction:
            conn.rollback()
        _sweep_stranded_receipts(conn, directory, unlinked_ids)


READ_DRAIN_SECONDS = 0.04


def _has_pending(directory):
    try:
        with os.scandir(directory) as entries:
            return any(e.name.endswith(".pending") for e in entries)
    except OSError:
        return False


def drain_for_read(store, seconds=READ_DRAIN_SECONDS):
    """Publish this session's queued events before a capture reads the store.

    Bounded by ``seconds`` so a hook keeps its time budget; whatever is still
    queued at the deadline stays durable on disk for the next drain."""
    directory = store._store_dir / (store.session_id + ".spool")
    if not _has_pending(directory):
        return
    deadline = time.monotonic() + seconds
    try:
        conn = store._connect()
        while True:
            drain(store, conn, deadline=deadline)
            if not _has_pending(directory) or time.monotonic() >= deadline:
                return
            time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
    except (OSError, sqlite3.Error):
        pass


def drain_collect(snapshot_dir, seconds=0.5, max_sessions=8):
    """Make bounded progress on pending events from inactive sessions."""
    from session_store import SessionStore

    root = snapshot_dir / "session-store"
    deadline = time.monotonic() + seconds
    count = 0
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if count >= max_sessions or time.monotonic() >= deadline:
                    break
                if not entry.name.endswith(".spool") or not entry.is_dir(follow_symlinks=False):
                    continue
                sid = entry.name[:-6]
                if not sid or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in sid):
                    continue
                with os.scandir(entry.path) as pending:
                    found = False
                    for item in pending:
                        if time.monotonic() >= deadline:
                            break
                        if item.name.endswith(".pending"):
                            found = True
                            break
                        _cleanup_interrupted(item)
                    if not found:
                        continue
                store = SessionStore(sid, snapshot_dir=snapshot_dir)
                try:
                    drain(store, store._connect(), deadline=deadline)
                except (OSError, sqlite3.Error):
                    pass
                finally:
                    store.close()
                count += 1
    except OSError:
        pass


def _cleanup_interrupted(entry):
    """Remove only old, unpublished files owned by a dead writer."""
    parts = entry.name.split(".")
    if (len(parts) != 3 or parts[2] != "writing" or len(parts[0]) != 32
            or any(c not in "0123456789abcdef" for c in parts[0]) or not parts[1].isdigit()):
        return
    try:
        if not entry.is_file(follow_symlinks=False) or entry.stat(follow_symlinks=False).st_mtime >= time.time() - 86400:
            return
        if owner_is_gone(int(parts[1])):
            os.unlink(entry.path)
    except OSError:
        pass
