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
