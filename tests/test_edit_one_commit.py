"""An Edit firing records everything in one commit, and a kill loses nothing.

The hook is run for real, in a forked copy of one warmed process, from the same
starting files each time. For the crash test it is killed right before and right
after every file and database call it makes, and the next drain then has to
leave a state the uninterrupted order of events could also have left.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(os.environ.get("EDIT_FIRING_ROOT") or Path(__file__).resolve().parent.parent)
pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="kills forked copies of the hook")

DRIVER = r'''
import hashlib, io, json, os, shutil, signal, sqlite3, sys, time
root, base, plan = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
snap, source, pristine = base + "/snap", base + "/a.py", base + "/pristine"
for part in ("/hooks", "/skills/token-optimizer/scripts"): sys.path.insert(0, root + part)
import posttooluse_runner as runner, context_intel, read_cache, activity_tracker, session_store, delta_diff, hook_late_output, hook_bg_queue
# From 8 waiting records on, the product starts a real worker that drains them beside us and outlives
# this folder. What the hook does by itself is measured here, so the worker is only counted.
asked = []
hook_bg_queue.ensure_worker = lambda snapshot_dir: asked.append(1) or True
from _measure import session_store_spool as spool
for old, new in plan.get("plant", ()):
    owner, name = old.split("."); setattr({"spool": spool}[owner], name, eval(new, {"spool": spool}))
SID, OTHER = "s-1", plan.get("agent", "")
text = "def f(a):\n    return a\n" * 40
def state(sid):
    found = {}
    db = "%s/session-store/%s.db" % (snap, sid)
    if os.path.exists(db):
        c = sqlite3.connect(db)
        assert c.execute("pragma integrity_check").fetchone()[0] == "ok"
        names = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        found["activity"] = [list(r) for r in c.execute("select tool_name, tool_bucket, has_error from activity_log order by timestamp")]
        found["mode"] = [r[0] for r in c.execute("select value from session_meta where key='current_mode'")]
        found["edited"] = c.execute("select count(*) from session_meta where key like 'checkpoint_edit:%'").fetchone()[0]
        found["row"] = [["new" if r[0] == os.stat(source).st_mtime_ns else "old", *r[1:]] for r in
                        c.execute("select mtime_ns, size_bytes, ranges_seen, read_count, content_hash is null, last_replacement_type from file_reads")]
        found["copy"] = ["new" if "# edited" in r[0] else "old" for r in c.execute("select content from cached_content")]
        found["receipts"] = c.execute("select count(*) from spool_receipts").fetchone()[0] if "spool_receipts" in names else 0
        c.close()
    d = "%s/session-store/%s.spool" % (snap, sid)
    found["queued"] = sorted(n.split(".")[-1] for n in os.listdir(d)) if os.path.isdir(d) else []
    return found
def store_for(sid): return session_store.SessionStore(sid, snapshot_dir=read_cache.Path(snap))
def change():  # what the model sent: the whole of what changed on disk
    old, new, tool = text, text + "# edited\n", plan.get("tool", "Edit")
    if tool == "Write": return dict(content=new)
    edit = dict(old_string=old, new_string=new)
    return dict(edits=[edit]) if tool == "MultiEdit" else edit if tool == "Edit" else dict(new_source=new)
def prepare():
    s = store_for(SID); s._connect(); s.close()
    open(source, "w").write(text); os.utime(source, ns=(10**18, 10**18))
    s = store_for(OTHER or SID)
    if plan.get("read", True):
        entry = dict(mtime_ns=10**18, size_bytes=len(text), ranges_seen=[[0, 0]], tokens_est=200, read_count=2, content_hash=delta_diff.content_hash(text))
        assert s.upsert_file_entry(source, entry)
        if plan.get("copy", True): s.upsert_cached_content(source, text, entry["content_hash"])
    else: s._connect()
    s.close()
    os.environ["TOKEN_OPTIMIZER_HOOK_STARTED_WALL"] = "1"
    if plan.get("waiting"):
        s, drain = store_for(SID), spool.drain
        if plan.get("busy"): spool.drain = lambda *a, **k: None  # another process holds the database
        for i in range(plan["waiting"]): activity_tracker.log_tool_use(s, "Read")
        spool.drain = drain; s.close()
    open(source, "a").write("# edited\n" + plan.get("formatter", ""))
    shutil.copytree(snap, pristine)
WATCH = {"execute", "executescript", "executemany", "commit", "rollback", "close", "connect", "open", "replace", "unlink", "mkdir", "fsync", "scandir", "write", "flush", "flock", "chmod"}
def hook(kill_at, report):
    seen, log = [0], {"sql": [], "sync": 0, "points": 0}
    real_connect, real_sync = session_store.session_store_guard.connect, os.fsync
    def connect(store, timeout):
        c = real_connect(store, timeout); c.set_trace_callback(log["sql"].append); return c
    def fsync(fd): log["sync"] += 1; return real_sync(fd)
    if not kill_at: session_store.session_store_guard.connect, os.fsync = connect, fsync
    def profile(frame, event, arg):
        if event in ("c_call", "c_return") and getattr(arg, "__name__", "") in WATCH:
            seen[0] += 1
            if seen[0] == kill_at: os.kill(os.getpid(), signal.SIGKILL)
    body = dict(session_id=SID, hook_event_name="PostToolUse", tool_use_id="t1", tool_name=plan.get("tool", "Edit"),
                tool_input=dict(file_path=source, **change()), tool_response=dict(filePath=source))
    if OTHER: body["agent_id"] = OTHER
    read = [json.dumps(body)]
    runner._read_hook_input = lambda: json.loads(read[0])
    for name, value in plan.get("budget", {}).items(): runner._SUBCOMMAND_BUDGETS[name] = ("none", [], value)
    if plan.get("budget"): runner._entry_budget = lambda m, a, fallback: fallback
    else: runner._RUNNER_TOTAL_BUDGET = 60.0
    if plan.get("locked"):
        holder = sqlite3.connect("%s/session-store/%s.db" % (snap, SID)); holder.execute("begin immediate")
    sys.setprofile(profile)
    runner.main()
    sys.setprofile(None)
    if plan.get("locked"): holder.rollback()
    log["points"] = seen[0]
    if report: json.dump(log, open(report, "w"))
def run(kill_at):
    shutil.rmtree(base + "/snap"); shutil.copytree(pristine, snap)
    pid = os.fork()
    if not pid:
        try: hook(kill_at, "" if kill_at else base + "/log.json")
        except BaseException: import traceback; traceback.print_exc(); os._exit(3)
        import gc; gc.collect(); sys.stdout.flush(); os._exit(0)
    code = os.waitpid(pid, 0)[1]
    if kill_at and code == 0: return None  # it finished before that call
    assert code == (signal.SIGKILL if kill_at else 0), (kill_at, code)
    before = [state(s) for s in filter(None, (SID, OTHER))]
    for sid in filter(None, (SID, OTHER)):
        s = store_for(sid); spool.drain_for_read(s, 5); s.close()
    return before, [state(s) for s in filter(None, (SID, OTHER))]
prepare()
before, after = run(0)
log = json.load(open(base + "/log.json"))
result = dict(before=before, after=after, points=log["points"], sync=log["sync"], sql=log["sql"], asked=len(asked))
if plan.get("crash"):
    result["crashed"] = []
    for n in range(1, 2000):
        killed = run(n)
        if killed is None: break
        result["crashed"].append(killed[1])
print("RESULT" + json.dumps(result))
'''


def play(tmp_path, **plan):
    (tmp_path / "cfg").mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "TOKEN_OPTIMIZER"))}
    env.update(HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(tmp_path / "cfg"), CLAUDE_PLUGIN_ROOT=str(REPO),
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"), PYTHONDONTWRITEBYTECODE="1")
    done = subprocess.run([sys.executable, "-c", DRIVER, str(REPO), str(tmp_path), json.dumps(plan)],
                          env=env, cwd=tmp_path, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0 and "RESULT" in done.stdout, done.stdout[-500:] + done.stderr[-3000:]
    return json.loads(done.stdout.split("RESULT", 1)[1])


def written(sql):
    """Transactions that changed something, one list of statements each."""
    found, now = [], None
    for line in sql:
        word = line.split(None, 1)[0].upper()
        if word == "BEGIN":
            now = []
        elif word in ("COMMIT", "ROLLBACK") and "TO" not in line.upper().split():
            if word == "COMMIT" and now:
                found.append(now)
            now = None
        elif word in ("INSERT", "UPDATE", "DELETE") and not line.startswith("--"):
            (now if now is not None else found.append([line]) or []).append(line)
    return found


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit", "NotebookEdit"])
def test_one_commit_and_no_extra_sync(tmp_path, tool):
    got = play(tmp_path, tool=tool)
    assert len(written(got["sql"])) == 1, got["sql"]
    assert got["sync"] == 0
    state, = got["before"]
    assert state == got["after"][0]  # nothing was left for a later drain
    assert state["activity"] == [[tool, "edit", 0]] and state["edited"] == 1
    # A notebook edit does not say what the whole file became, so its copy goes.
    assert state["row"][0][0] == "new" and state["copy"] == ([] if tool == "NotebookEdit" else ["new"])
    assert not state["queued"] and not state["receipts"]


@pytest.mark.parametrize("plan", [dict(read=False), dict(copy=False), dict(agent="agent-7"), dict(waiting=5)])
def test_one_commit_per_database(tmp_path, plan):
    got = play(tmp_path, **plan)
    assert len(written(got["sql"])) == (2 if "agent" in plan else 1), got["sql"]
    assert got["before"][0]["activity"] == [["Edit", "edit", 0]]
    assert got["before"][-1]["edited"] == 1
    assert len(got["before"][0]["queued"]) == plan.get("waiting", 0)


def test_a_copy_the_model_never_saw_goes_in_the_same_commit(tmp_path):
    got = play(tmp_path, formatter="# formatted\n")
    assert len(written(got["sql"])) == 1, got["sql"]
    state, = got["before"]
    assert state["row"][0][0] == "new" and state["copy"] == [] and state["edited"] == 1


def test_a_full_queue_is_still_drained(tmp_path):
    # The 32nd record drains the queue itself, so an edit only meets a full one when that was not possible.
    got = play(tmp_path, waiting=40, busy=True)
    state, = got["before"]
    assert got["asked"] == 31 - 7  # records 8 to 31 ask for the worker
    # One drain is limited to 0.1 s, so a slow machine leaves some for the next.
    assert len(state["queued"]) < 40 and len(state["activity"]) > 1
    assert ["Edit", "edit", 0] in state["activity"] and not state["receipts"]


def test_a_busy_database_leaves_synced_records(tmp_path):
    got = play(tmp_path, locked=True)
    assert got["before"][0]["queued"] == ["pending", "pending"] and got["sync"] >= 2
    assert got["after"][0]["activity"] == [["Edit", "edit", 0]] and got["after"][0]["edited"] == 1


@pytest.mark.parametrize("skipped", ["read_cache --invalidate", "context_intel"])
def test_a_skipped_handler_does_not_hold_the_record_back(tmp_path, skipped):
    state, = play(tmp_path, budget={skipped: 0.0})["before"]
    if skipped == "context_intel":
        assert state["edited"] == 1 and not state["activity"]
    else:
        assert state["activity"] == [["Edit", "edit", 0]] and state["edited"] == 0
    assert not state["queued"]


def check_crashes(got):
    whole, = got["after"]
    assert len(got["crashed"]) > 100
    for n, (state,) in enumerate(got["crashed"], 1):
        assert state["activity"] in ([], whole["activity"]), (n, state)
        assert state["edited"] in (0, 1) and state["edited"] <= len(state["activity"]), (n, state)
        assert not state["receipts"] and "pending" not in state["queued"], (n, state)
        # Never a refreshed row beside the copy from before the edit.
        assert not (state["row"][0][0] == "new" and state["copy"] == ["old"]), (n, state)
        if state["row"][0][0] == "new":
            assert state["edited"] == 1, (n, state)
    kinds = {json.dumps(s) for s in got["crashed"]}
    assert len(kinds) > 2  # it was killed before, between and after the records


def test_a_kill_at_any_point_loses_and_repeats_nothing(tmp_path):
    check_crashes(play(tmp_path, crash=True))


@pytest.mark.parametrize("plant", [
    # The files go before the commit instead of after it.
    ("spool.apply_firing", "(lambda real: lambda store, conn: (lambda e: (spool.settle_firing(e), e)[1])(real(store, conn)))(spool.apply_firing)"),
    # A replayed record is stored twice.
    ("spool._record_activity", "(lambda real: lambda conn, data: real(conn, {k: v for k, v in data.items() if k != 'firing'}))(spool._record_activity)"),
])
def test_a_broken_firing_is_noticed(tmp_path, plant):
    got = play(tmp_path, crash=True, plant=[plant])
    with pytest.raises(AssertionError):
        check_crashes(got)
