"""A page never shows an uncorrected total as finished.

The one-time correction of old bookings stopped after 20 seconds, also in a page
build, and nothing said that the total was still too high. Synthetic history only.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_booked_correction import (  # noqa: F401 (measure is a fixture)
    booked_correction, collected_before_the_upgrade, db, followed_nudge, measure, session, shortened_output,
    structural_ledger, trim, voids)
from _measure import archive_proof, report_work, savings_headline, savings_story, selfheal_guard
from test_savings_story_render import base, story

PAGE = "generate_standalone_dashboard"


@contextlib.contextmanager
def build(m, name):
    work = report_work.Pass(m)
    work.name, work.brisk, work.deadline = name, False, float("inf")
    token = report_work._active.set(work)
    try:
        yield
    finally:
        report_work._active.reset(token)
        if work.db is not None:
            work.db.close()


@pytest.fixture
def slow(monkeypatch):
    """Every look at the clock costs 15 seconds: one or two transcripts per pass."""
    now = [0.0]

    def monotonic():
        now[0] += 15
        return now[0]
    monkeypatch.setattr(booked_correction, "time", SimpleNamespace(monotonic=monotonic))


def closed(m, tid):
    return next(t for t in structural_ledger.load_trims(m.SNAPSHOT_DIR) if t["id"] == tid)["closed_at"]


def lab(m, tool="mcp__lab__run", sessions=2):
    """A server this project switched off, and the session that loaded it again."""
    tid = trim(m, "mcp_tools", "lab", "project:-w", 3000, 0, 11, "apply_safe", evidence="settings.bak")
    for n in range(1, sessions):
        session(m, n, 10 - n)
    path = session(m, sessions, 10 - sessions, tools=[tool])
    collected_before_the_upgrade(m)
    return tid, path


@pytest.mark.parametrize("name", sorted(archive_proof.REPORTS))
def test_a_page_build_finishes_the_correction(measure, slow, name):  # noqa: F811
    tid, _ = lab(measure, sessions=4)
    rows = [shortened_output(measure, n) for n in range(11, 16)]
    with build(measure, name):
        assert booked_correction.run_once(measure)["done"] is True
    assert closed(measure, tid) and set(voids(measure)) == set(rows)


@pytest.mark.parametrize("name", [None, archive_proof.WORKER, "collect_sessions"])
def test_everything_else_stops_after_20_seconds(measure, slow, name):  # noqa: F811
    rows = [shortened_output(measure, n) for n in range(11, 16)]
    with build(measure, name) if name else contextlib.nullcontext():
        assert booked_correction.run_once(measure)["done"] is False
    assert 0 < len(voids(measure)) < len(rows)


def test_a_stopped_page_build_keeps_what_it_found(measure, slow, monkeypatch):  # noqa: F811
    rows = [shortened_output(measure, n) for n in range(11, 16)]
    real, passes = booked_correction._run, []

    def run(*args):
        if len(passes) == 2:
            raise KeyboardInterrupt
        passes.append(1)
        return real(*args)
    monkeypatch.setattr(booked_correction, "_run", run)
    with build(measure, PAGE), pytest.raises(KeyboardInterrupt):
        booked_correction.run_once(measure)
    assert 0 < len(voids(measure)) < len(rows)
    with db(measure) as conn:
        assert booked_correction.receipt(conn)["done"] is False


def test_an_unfinished_correction_never_shows_a_finished_number(measure, monkeypatch):  # noqa: F811
    lab(measure)
    with monkeypatch.context() as stopped:
        stopped.setattr(booked_correction, "SCAN_SECONDS", -1.0)
        summary = measure._get_merged_savings(days=30)
        action = measure._action_savings_components(summary)
    assert summary["correction_open"] is True
    assert action["costs_pending"] is True and "so far" in savings_story.so_far(action)
    paid = dict(action, net_total_usd=5000.0, pricing_complete=True)
    assert savings_headline.build({"action_savings": paid})["display"] is None
    page = base()
    page["action_savings"].update({k: action[k] for k in ("costs_pending", "costs_pending_sessions", "proofs_pending")})
    html = story({"runtime": "claude", "savings": page})
    assert ", so far" in html and "Still checking older sessions" in html

    summary = measure._get_merged_savings(days=30)          # nothing stops this one
    action = measure._action_savings_components(summary)
    assert summary["correction_open"] is False and savings_story.so_far(action) == ""
    assert savings_headline.build({"action_savings": dict(action, net_total_usd=5000.0, pricing_complete=True)})["display"]


def test_what_can_never_be_checked_does_not_hold_it_open(measure):  # noqa: F811
    followed_nudge(measure, 1, 5, None)                     # its transcript is gone
    summary = measure._get_merged_savings(days=30)
    with db(measure) as conn:
        receipt = booked_correction.receipt(conn)
    assert (receipt["done"], receipt["unchecked"]) == (True, 1)
    assert summary["correction_open"] is False and not savings_story.costs_pending(summary)["costs_pending"]


@pytest.mark.skipif(os.name == "nt" or not getattr(os, "geteuid", lambda: 1)(), reason="needs file permissions that count")
@pytest.mark.parametrize("what", ["file", "folder"])
def test_a_session_that_cannot_be_read_is_skipped(measure, what):  # noqa: F811
    tid, later = lab(measure)
    first = later.with_name(later.name.replace("00000002", "00000001"))
    locked = first if what == "file" else first.parent
    mode = locked.stat().st_mode
    locked.chmod(0)
    try:
        receipt = booked_correction.run_once(measure)
    finally:
        locked.chmod(mode)
    assert receipt["done"] is True
    if what == "file":
        assert receipt["unchecked"] == 1 and closed(measure, tid)     # and the next session is still looked at


@pytest.mark.parametrize("tool", ["mcp__lab__run", "mcp__LAB__run"])
def test_the_server_is_found_line_by_line(measure, monkeypatch, tool):  # noqa: F811
    tid, path = lab(measure, tool)
    lines = path.read_bytes().splitlines()
    lines.append(lines.pop(1))                              # now the last line, and without a line end
    stat = path.stat()
    path.write_bytes(b"\n".join(lines))
    os.utime(path, (stat.st_atime, stat.st_mtime))
    whole = Path.read_bytes

    def read_bytes(self):
        assert self.suffix != ".jsonl" or "projects" not in self.parts, "a whole transcript in memory"
        return whole(self)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert booked_correction.run_once(measure)["done"] is True
    assert closed(measure, tid)


def test_the_search_stops_at_the_first_hit(measure, monkeypatch):  # noqa: F811
    lab(measure, sessions=1)
    real, read = booked_correction._lines, []
    monkeypatch.setattr(booked_correction, "_lines", lambda path: (read.append(line) or line for line in real(path)))
    assert booked_correction.run_once(measure)["done"] is True
    assert len(read) == 2                                   # of seven


@pytest.mark.parametrize("kind", ["server", "output", "nudge"])
def test_every_transcript_brings_a_rest(measure, monkeypatch, kind):  # noqa: F811
    def rests(n):
        if kind == "server":
            session(measure, n, 5)
        elif kind == "output":
            shortened_output(measure, n)
        else:
            followed_nudge(measure, n, 5, "manual")
    if kind == "server":
        trim(measure, "mcp_tools", "lab", "project:-w", 3000, 0, 11, "apply_safe", evidence="settings.bak")
    for n in (1, 2, 3):
        rests(n)
    collected_before_the_upgrade(measure) if kind == "server" else None
    taken = []
    monkeypatch.setattr(report_work, "checkpoint", lambda: taken.append(1))
    with build(measure, PAGE):
        assert booked_correction.run_once(measure)["done"] is True
    assert len(taken) >= 3


@pytest.mark.parametrize("gone", [True, False])
def test_a_refused_handover_never_ends_the_worker(tmp_path, monkeypatch, gone):
    def refuse(self, *args, **kwargs):
        raise FileNotFoundError(self) if gone else PermissionError(self)
    monkeypatch.setattr(Path, "unlink", refuse)
    host = SimpleNamespace(SNAPSHOT_DIR=tmp_path, _spawn_detached_dashboard_selfheal=lambda force: None)
    assert selfheal_guard.hand_over(host, 9, now=50) is False
