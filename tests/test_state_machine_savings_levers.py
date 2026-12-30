"""Policy publication across the shared loss window."""
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))

from _measure import listing_trim, skill_bodies, tool_loading


DAY = 86400
NOW = 1_800_000_000


def check_loss_window(module, field, candidate, retained, tmp_path, monkeypatch):
    facade = SimpleNamespace(QUALITY_CACHE_DIR=tmp_path, detect_runtime=lambda: "claude")
    monkeypatch.setenv(module.SWITCH, "1")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(
            "CREATE TABLE savings_events (timestamp TEXT, event_type TEXT, cost_saved_usd REAL, session_uuid TEXT)"
        )
        conn.executemany("INSERT INTO savings_events VALUES (?, ?, ?, ?)", [
            (datetime.fromtimestamp(NOW - 29 * DAY).isoformat(), module.EVENT, -2, str(i))
            for i in range(4)
        ])
        conn.execute("INSERT INTO savings_events VALUES (?, ?, ?, ?)",
                     (datetime.fromtimestamp(NOW).isoformat(), "unrelated_event", -10, "other"))
        module.ensure_schema(conn)
        if module is not skill_bodies:
            table = "tool_loading_sessions" if module is tool_loading else "listing_trim_sessions"
            conn.executemany(
                f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?)",
                [(str(i), NOW, json.dumps([candidate]), "[]", NOW) for i in range(12)],
            )
        path = tmp_path / module.POLICY_FILE
        assert module.refresh_policy(facade, conn, now=NOW)["state"] == "FRESH"
        assert json.loads(path.read_text())[field] == retained[field]
        conn.execute("INSERT INTO savings_events VALUES (?, ?, ?, ?)",
                     (datetime.fromtimestamp(NOW - 29 * DAY).isoformat(), module.EVENT, 9, "fifth"))
        assert module.refresh_policy(facade, conn, now=NOW)["state"] == "FRESH"
        conn.execute("UPDATE savings_events SET cost_saved_usd = 1 WHERE session_uuid = 'fifth'")
        assert module.refresh_policy(facade, conn, now=NOW)["state"] == "LOSING"
        policy = json.loads(path.read_text())
        assert policy[field] == (True if module is skill_bodies else [])
        assert all(policy[k] == v for k, v in retained.items() if k != field)
        assert module.refresh_policy(facade, conn, now=NOW + DAY)["state"] == "LOSING"
        assert module.refresh_policy(facade, conn, now=NOW + DAY + 1)["state"] == "FRESH"
        assert json.loads(path.read_text())[field] == retained[field]


def test_tool_loading_pauses_and_retries(tmp_path, monkeypatch):
    check_loss_window(tool_loading, "tools", "Workflow", {"tools": ["Workflow"], "group": True}, tmp_path, monkeypatch)


def test_listing_trim_pauses_and_retries(tmp_path, monkeypatch):
    check_loss_window(listing_trim, "servers", "garden", {"servers": ["garden"], "known": ["garden"]}, tmp_path, monkeypatch)


def test_skill_bodies_pauses_and_retries(tmp_path, monkeypatch):
    check_loss_window(skill_bodies, "off", None, {"off": False}, tmp_path, monkeypatch)


def test_audit_offer_requires_winning_the_marker_claim(tmp_path, monkeypatch):
    from _measure import routing_default

    facade = SimpleNamespace(SNAPSHOT_DIR=tmp_path)
    monkeypatch.setattr(routing_default, "_trims_recorded", lambda _: False)
    read_marker = routing_default._read_marker
    second = []

    def competing_read(f, name):
        with monkeypatch.context() as concurrent:
            concurrent.setattr(routing_default, "_read_marker", read_marker)
            routing_default._maybe_offer_audit(f, second)
        return None

    monkeypatch.setattr(routing_default, "_read_marker", competing_read)
    first = []
    routing_default._maybe_offer_audit(facade, first)
    assert second == [routing_default.AUDIT_OFFER_TEXT]
    assert first == []


def test_listing_check_recovers_from_non_object_cache(tmp_path):
    from _measure import structural_listing

    path = tmp_path / structural_listing.CACHE_FILE
    path.write_text("[]", encoding="utf-8")
    trims = [{"component": "skills", "scope": "global", "ts": "cut", "ts_epoch": NOW,
              "tokens_before": 100, "tokens_after": 40}]
    structural_listing.apply_listing_check(trims, [], 4, data_dir=tmp_path)
    assert trims[0]["listing_check"] == "pending"
    assert trims[0]["tokens"] == 0


def test_listing_policy_can_write_after_interrupted_lock_creation(tmp_path):
    import skill_listing_policy as policy

    path = policy.policy_path(tmp_path)
    path.parent.mkdir()
    path.write_text(json.dumps(policy._blank_state("idle")), encoding="utf-8")
    lock = path.parent / policy.LOCK_FILE_NAME
    lock.write_text("999999 1.0", encoding="utf-8")
    os.utime(lock, (1, 1))

    assert policy.record_recently_used_skills(tmp_path, ["example"])
    assert json.loads(path.read_text())["recently_used_since_apply"] == ["example"]
    with policy._PolicyWriterLock(path.parent):  # only a living writer holds others up
        with pytest.raises(TimeoutError):
            with policy._PolicyWriterLock(path.parent, timeout_s=0.05):
                pass
    with policy._PolicyWriterLock(path.parent, timeout_s=0.05):
        pass


def test_an_open_older_session_sees_and_respects_a_live_policy_writer(tmp_path):
    """Versions up to 5.13.90 look only for a lock file with the writer's pid in it."""
    import skill_listing_policy as policy

    folder = policy.policy_path(tmp_path).parent
    lock = folder / policy.LOCK_FILE_NAME
    with policy._PolicyWriterLock(folder):
        assert json.loads(lock.read_text())["pid"] == os.getpid()
    assert not lock.exists()
    lock.write_text(json.dumps({"pid": os.getpid(), "ts": 4e9}), encoding="utf-8")  # the older session's
    with pytest.raises(TimeoutError):
        with policy._PolicyWriterLock(folder, timeout_s=0.05):
            pass
    lock.unlink()
    with policy._PolicyWriterLock(folder, timeout_s=0.05):  # the failed try kept nothing
        pass


def test_routing_history_survives_an_interrupted_append(tmp_path):
    from _measure import routing_default

    path = tmp_path / routing_default.HISTORY
    path.write_text('{"injected_at":"2026-01-01"}\n{"removed_', encoding="utf-8")
    facade = SimpleNamespace(SNAPSHOT_DIR=tmp_path)
    assert routing_default.routing_credit_intervals(facade) == [("2026-01-01", None)]
    routing_default._append_interval(tmp_path, {"removed_at": "2026-01-02"})
    assert routing_default.routing_credit_intervals(facade) == [("2026-01-01", "2026-01-02")]
