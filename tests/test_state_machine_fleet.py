"""Regression coverage for fleet audit publication scope."""

import importlib
import sqlite3
import sys
from pathlib import Path


def test_scoped_audit_preserves_other_hosts_findings(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    scripts = Path(__file__).resolve().parents[1] / "skills" / "fleet-auditor" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    fleet = importlib.import_module("fleet")
    db = tmp_path / "fleet.db"
    monkeypatch.setattr(fleet, "FLEET_DB", db)
    conn = fleet._init_fleet_db()
    with conn:
        conn.executemany(
            "INSERT INTO fleet_waste (system, waste_type, tier) VALUES (?, 'fixture', 1)",
            [("cursor",), ("openclaw",)],
        )
    conn.close()

    fleet.cmd_audit(["--system", "cursor", "--json"])

    with sqlite3.connect(db) as conn:
        remaining = conn.execute("SELECT system FROM fleet_waste").fetchall()
    assert remaining == [("openclaw",)]


def test_two_fleet_commands_can_set_up_and_scan_at_once(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "skills" / "fleet-auditor" / "scripts"))
    fleet = importlib.import_module("fleet")
    monkeypatch.setattr(fleet, "FLEET_DB", tmp_path / "fleet.db")
    conn = fleet._init_fleet_db()

    class Stale:
        """The other command's view: it looked before this one had finished setting up."""
        def execute(self, sql, *args):
            if sql.startswith(("SELECT value FROM fleet_meta", "PRAGMA table_info")):
                return conn.execute("SELECT 1 WHERE 0")
            return conn.execute(sql, *args)

        def commit(self):
            conn.commit()

    monkeypatch.setattr(fleet, "init_sqlite_db", lambda *_args: Stale())
    fleet._init_fleet_db()

    run = fleet.AgentRun(system="cursor", session_id="s", source_path="p", agent_name="a", project="x",
                         timestamp=fleet.datetime(2026, 1, 1), duration_seconds=1.0,
                         tokens=fleet.TokenBreakdown(), cost_usd=0.0, model="m", context_window_size=1,
                         run_type="manual", outcome="success", message_count=1)
    assert [fleet._insert_run(conn, run) for _scan in range(2)] == [1, 0]
    conn.close()
