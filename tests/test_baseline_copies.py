"""A baseline that is replaced is never lost, and a copy follows no link.

Every figure here is invented.
"""
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# The measure that `snap` patches, never a second copy (see test_handover_same_era.py).
from test_baseline_proof import _anchor, _as, _ledger, _state, card, install_baseline, measure, snap  # noqa: F401


def _f(runtime="claude"):
    return SimpleNamespace(json=json, detect_runtime=lambda: runtime)


def _copies(folder):
    return sorted(p.read_text() for p in folder.glob("b.*.json") if p.is_file())


def test_a_second_foreign_baseline_does_not_lose_the_newer_one(tmp_path):
    path = tmp_path / "b.json"
    for n in (1, 2, 2):
        path.write_text(json.dumps({"runtime": "codex", "n": n}))
        assert card.park_foreign(_f(), path) is True
    assert _copies(tmp_path) == ['{"runtime": "codex", "n": 1}', '{"runtime": "codex", "n": 2}']


@pytest.mark.parametrize("stamp", ["codex", None])
def test_a_failed_copy_stops_the_replacement(snap, monkeypatch, stamp):
    _as(monkeypatch, "hermes")
    path = snap / "workload_anchor.json"
    old = dict(_anchor(100), **({"runtime": stamp} if stamp else {}))
    path.write_text(json.dumps(old))
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")

    def full(*_a, **_k):
        raise OSError(28, "disk full")
    monkeypatch.setattr(card, "keep_copy", full, raising=False)
    monkeypatch.setattr("shutil.copy2", full)
    measure._stable_workload_anchor(_anchor(50)["metrics"], "2031-02")
    assert json.loads(path.read_text()) == old


def test_an_unproven_unstamped_anchor_is_kept_before_it_is_replaced(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    path = snap / "workload_anchor.json"
    path.write_text(json.dumps(_anchor(100)))
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")  # proof that it counted Claude rows
    measure._stable_workload_anchor(_anchor(50)["metrics"], "2031-02")
    assert json.loads(path.read_text())["month"] == "2031-02"
    assert [json.loads(p.read_text())["month"] for p in snap.glob("workload_anchor.*.json")] == ["2031-01"]


@pytest.mark.parametrize("name", ["b.codex.json", "b.codex.2.json"])
@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_copy_goes_beside_a_link_and_never_through_it(tmp_path, name):
    path, target = tmp_path / "b.json", tmp_path / "elsewhere.json"
    (tmp_path / "b.codex.json").write_text("an older one")
    (tmp_path / name).unlink(missing_ok=True)
    (tmp_path / name).symlink_to(target)
    path.write_text(json.dumps({"runtime": "codex"}))
    assert card.park_foreign(_f(), path) is True
    assert not target.exists() and path.read_text() in _copies(tmp_path)


def _rebuilds(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    fresh = _state(runtime="hermes")
    fresh["window"] = {"start": "2031-02-01", "end": "2031-02-28", "elapsed": True}
    monkeypatch.setattr(measure, "_compute_baseline_state", lambda: json.loads(json.dumps(fresh)))
    old = _state(runtime="claude", note="the last copy")
    (snap / "baseline_state.json").write_text(json.dumps(old))
    return old


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_the_versioned_backup_never_follows_a_dangling_link(snap, monkeypatch):
    _rebuilds(snap, monkeypatch)
    target = snap / "elsewhere" / "taken.json"
    target.parent.mkdir()
    (snap / ("baseline_state.v%s.json" % measure._BASELINE_VERSION)).symlink_to(target)
    measure._get_baseline_state()
    assert not target.exists()


def test_the_versioned_backup_does_not_settle_for_an_older_one(snap, monkeypatch):
    old = _rebuilds(snap, monkeypatch)
    old.pop("runtime")
    (snap / "baseline_state.json").write_text(json.dumps(old))
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")
    (snap / ("baseline_state.v%s.json" % measure._BASELINE_VERSION)).write_text("an older one")
    measure._get_baseline_state()
    assert "the last copy" in "".join(p.read_text() for p in snap.glob("baseline_state.*.json"))


def test_no_verified_copy_means_the_baseline_file_stays(snap, monkeypatch):
    old = _rebuilds(snap, monkeypatch)

    def full(*_a, **_k):
        raise OSError(28, "disk full")
    monkeypatch.setattr(card, "keep_copy", full, raising=False)
    monkeypatch.setattr("shutil.copy2", full)
    measure._get_baseline_state()
    assert json.loads((snap / "baseline_state.json").read_text()) == old


def test_moving_a_leaked_baseline_aside_keeps_the_earlier_one(snap, monkeypatch):
    monkeypatch.setattr(install_baseline, "_counted_leaked_rows", lambda f, s: True)
    for text in ('{"n": 1}', '{"n": 2}'):
        (snap / "baseline_state.json").write_text(text)
        assert install_baseline.drop_leaked(measure) is True
    assert sorted(p.read_text() for p in snap.glob("baseline_state.leaked*.json")) == ['{"n": 1}', '{"n": 2}']


def test_a_rebuild_keeps_an_unstamped_anchor_it_cannot_claim(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    monkeypatch.setattr(measure, "_use_hermes_session_adapter", lambda: True)
    monkeypatch.setattr(measure, "_collect_hermes_sessions", lambda **k: 0)
    (snap / "workload_anchor.json").write_text(json.dumps(_anchor(100)))
    measure.collect_sessions(rebuild=True)
    assert [json.loads(p.read_text())["month"] for p in snap.glob("workload_anchor*.json")] == ["2031-01"]
