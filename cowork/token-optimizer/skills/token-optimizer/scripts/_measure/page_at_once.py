"""`dashboard` shows the last page at once and makes the new one behind it.

The state is written into the last page itself, not beside it: the page's own
security rule lets it load nothing else, and it is opened from disk as often as
from the local server. The note works on a page of any version. The page keeps
its file time. The new page replaces the file and with it the note.
"""
import contextlib
import json
import os
import re
import signal
import tempfile
import threading
import time
from datetime import datetime

from . import _compat

BEAT_S = 60          # a running build signs its note this often
SILENT_S = 180       # no sign for so long: it was killed
BEHIND_S = 3600      # a build in the slow background gives no signs
_NOTE = re.compile(rb"<!--to-renewal-->.*?<!--/to-renewal-->\n?", re.S)
_WINDOWS = os.name == "nt"
_DATA = "window.__TOKEN_DATA__ = "
_HTML = """<!--to-renewal--><div id="to-renewal" role="status" style="position:sticky;top:0;z-index:9999;padding:12px 20px;font-size:16px;font-weight:600;text-align:center;background:var(--c-surface,#13151a);color:var(--c-text-main,#fff);border-bottom:2px solid var(--c-border-strong,#888)"></div><script>
(function () {
  var S = %s;
  var box = document.getElementById('to-renewal'), http = location.protocol.indexOf('http') === 0, size = null;
  document.body.insertBefore(box, document.body.firstChild);
  function clock(s) {
    var d = new Date(s * 1000), today = d.toDateString() === new Date().toDateString();
    return (today ? '' : d.toLocaleDateString('en-US', {month: 'short', day: 'numeric'}) + ', ') +
      d.toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'});
  }
  function paint() {
    var again = ' Run the dashboard command again to retry.', bad = true, text;
    if (S.state === 'failed') text = 'Renewing failed at ' + clock(S.at) + '.' + again;
    else if (Date.now() / 1000 > S.at + S.limit) text = 'Renewing did not finish.' + again;
    else {
      bad = false;
      text = {behind: 'The new page takes longer. It is being made in the background and appears here by itself.',
        busy: 'Another report is running, so this page is not renewed yet. If no new page appears in a few minutes, run the dashboard command again.'
      }[S.state] || 'Renewing. The new page appears here by itself.';
    }
    box.textContent = 'As of ' + clock(S.page) + '. ' + text;
    box.style.color = bad ? 'var(--c-waste,#f87171)' : 'var(--c-text-main,#fff)';
    box.setAttribute('role', bad ? 'alert' : 'status');
  }
  // The view is in the address. The place in it is not.
  var col = document.querySelector('.main-col'), key = 'to-renewal-place';
  try {
    var place = JSON.parse(sessionStorage.getItem(key) || 'null');
    sessionStorage.removeItem(key);
    if (place) setTimeout(function () { window.scrollTo(0, place[0]); if (col) col.scrollTop = place[1]; }, 600);
  } catch (e) {}
  function reload() {
    try { sessionStorage.setItem(key, JSON.stringify([window.scrollY, col ? col.scrollTop : 0])); } catch (e) {}
    location.reload();
  }
  function ask(method) { return fetch(location.pathname, {method: method, cache: 'no-store', credentials: 'include'}); }
  function look() {
    paint();
    if (S.state === 'failed') return;
    if (!http) { reload(); return; }
    ask('HEAD').then(function (r) {
      if (!r.ok) return;
      if (Date.parse(r.headers.get('Last-Modified')) / 1000 > S.file) { reload(); return; }
      var now = r.headers.get('Content-Length');
      if (now === size) return;
      return ask('GET').then(function (r) { return r.text(); }).then(function (page) {
        var note = /var S = (\\{.*?\\});/.exec(page);
        if (!note) { reload(); return; }
        size = now; S = JSON.parse(note[1]); paint();
      });
    }).catch(function () {});
  }
  paint();
  if (http) look();
  setInterval(look, http ? 2000 : 15000);
})();
</script><!--/to-renewal-->
"""


_shown = None  # the page this command shows while it makes the next one


class Shown:
    """The page that is on the screen while the next one is made. ValueError when it is damaged."""

    def __init__(self, paths):
        self.pages = {path: os.stat(path).st_mtime_ns for path in paths}
        with open(paths[0], encoding="utf-8") as fh:
            page = fh.read()
        if not page.rstrip().endswith("</html>") or _DATA not in page:
            raise ValueError("not a whole page")
        data = json.JSONDecoder().raw_decode(page.split(_DATA, 1)[1])[0]
        try:
            self.time = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00")).timestamp()
        except (AttributeError, KeyError, TypeError, ValueError):
            if not isinstance(data, dict) or not data:
                raise ValueError("a page without numbers") from None
            self.time = self.pages[paths[0]] / 1e9
        self.beats, self.end, self.writing, self.thread = 0, threading.Event(), threading.Lock(), None

    def clock(self):
        then, today = time.localtime(self.time), time.localtime()
        return time.strftime("%H:%M" if then[:3] == today[:3] else "%Y-%m-%d %H:%M", then)

    def renewed(self):
        path, stamp = next(iter(self.pages.items()))
        try:
            return os.stat(path).st_mtime_ns != stamp
        except OSError:
            return False

    def state(self, state, stamp, limit, pad=""):
        return {"state": state, "page": int(self.time), "file": stamp // 10**9, "at": int(time.time()), "limit": limit, "pad": pad}

    def note(self, state, limit=BEHIND_S):
        """Write the state into each page that is still the one shown."""
        # The page asks for the length only. Every new note has another one.
        pad = " " * (self.beats % 2 if state == "running" else 6)
        for path, stamp in self.pages.items():
            try:
                _write_note(path, stamp, self.state(state, stamp, limit, pad))
            except OSError:
                pass  # the command's own lines still say it

    def start(self):
        """The note says it is running, and keeps saying it for as long as that is true."""
        def beat():
            while not self.end.wait(BEAT_S):
                with self.writing:
                    if self.end.is_set():
                        return
                    if self.renewed():
                        continue  # an early page: `renewing` takes it over in a moment
                    self.beats += 1
                    self.note("running", SILENT_S)
        self.note("running", SILENT_S)
        self.thread = threading.Thread(target=beat, name="to-page-note", daemon=True)
        self.thread.start()

    def stop(self):
        self.end.set()
        with self.writing:
            pass  # a note that is being written is the last one


def sign(path):
    """Put the note into an early page before anybody can open it: it waits for the full one."""
    try:
        early = Shown([str(path)])
        stamp = time.time_ns()  # set by hand: Windows may report the time of a new file late
        _write_note(str(path), stamp, early.state("running" if _shown else "behind", stamp, SILENT_S if _shown else BEHIND_S), private=True)
    except (OSError, ValueError):
        pass  # then the page is right, but does not move on by itself


def renewing():
    """An early page replaced the shown one, so from now on that one is kept up to date."""
    if _shown:
        with _shown.writing:
            for path in _shown.pages:
                with contextlib.suppress(OSError):
                    _shown.pages[path] = os.stat(path).st_mtime_ns


def waits(paths):
    """Somebody asked for a page that has to wait. The last one says so and moves on by itself."""
    if _shown:
        return  # `finish` says it
    with contextlib.suppress(OSError, ValueError, IndexError):
        Shown([str(path) for path in paths if os.path.isfile(path)]).note("behind")


def swap(tmp, path, still=lambda: True):
    """os.replace, while `still` holds. Windows refuses it while somebody has the page open,
    which lasts for moments: then it is tried again for two seconds, not given up. A hook never waits."""
    wait = _WINDOWS and not os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL")
    for left in range(20, -1, -1):
        if not still():
            return
        try:
            return os.replace(tmp, path)
        except PermissionError:
            if not wait or not left:
                raise
            time.sleep(0.1)


def _write_note(path, stamp, state, private=False):
    with open(path, "rb") as fh:
        shown = fh.read()
    page = _NOTE.sub(b"", shown)
    head, end, tail = page.rpartition(b"</body>")
    if not end:
        return
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".dash-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            note = (_HTML % json.dumps(state)).encode("ascii")
            if len(head + note + end + tail) == len(shown):  # the note before this one was not written
                note = (_HTML % json.dumps(dict(state, pad=state["pad"] + " "))).encode("ascii")
            fh.write(head + note + end + tail)
        os.utime(tmp, ns=(stamp, stamp))
        if private:
            swap(tmp, path)
        else:
            swap(tmp, path, lambda: os.stat(path).st_mtime_ns == stamp)  # a newer page has no need of a note
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _stopped(signum, _frame):
    raise SystemExit(128 + signum)


def _on_stop(handler, only):
    """A closed terminal or a kill ends the build like a crash: the page has to say so."""
    for name in ("SIGHUP", "SIGTERM"):
        try:
            if signal.getsignal(getattr(signal, name)) == only:
                signal.signal(getattr(signal, name), handler)
        except (AttributeError, ValueError, OSError):
            pass  # Windows has no SIGHUP, and only the main thread may ask


def show(facade):
    """Open the last page with its time on it. None when there is no page to show."""
    global _shown
    paths = [str(facade.DASHBOARD_PATH), str(facade.RUNTIME_DIR / "_backups" / "token-optimizer" / "dashboard.html")]
    try:
        shown = Shown(paths[:1] + [path for path in paths[1:] if path != paths[0] and os.path.isfile(path)])
    except (OSError, ValueError) as error:
        if not _report_running(facade):
            print("  Making your first page. It reads your whole history once, which can take several minutes."
                  if isinstance(error, FileNotFoundError) else "  The last page is damaged. Making a new one.")
            print("  It opens when it is ready.", flush=True)
        return None
    if not facade._dashboard_on_disk_is_newer(facade.DASHBOARD_PATH):
        _on_stop(_stopped, signal.SIG_DFL)
        _shown = shown
        shown.start()
        print("  This is the last page, as of %s. Renewing it now; the open page switches over by itself." % shown.clock(),
              flush=True)
    facade._open_dashboard(fallback_filepath=paths[0])
    return shown


def finish(facade, shown, out, timed_out=False, behind=False):
    """Say on the page and here how the renewal ended."""
    global _shown
    _shown = None  # a later build in this process has no page on the screen
    _on_stop(signal.SIG_DFL, _stopped)
    if shown is None or shown.thread is None:
        return
    shown.stop()
    if out and shown.renewed():
        print("  Renewed.")
    elif (out or timed_out) and not behind and _report_running(facade):
        from . import report_work  # the command said it when it met the other report
        shown.note("behind" if report_work.outcome["requested"] else "busy")
    elif behind:
        shown.note("behind")
        print("  The new page is still being made in the background. The open page shows the numbers as of %s until then."
              % shown.clock())
    else:
        shown.note("failed")
        print("  [Error] The page could not be renewed. The open page still shows the numbers as of %s." % shown.clock())


def being_made(facade):
    """Is a background build making the page? Then a quiet run without one has not failed:
    the SessionEnd hooks of older versions run it, and its code ends their session."""
    if os.environ.get("TOKEN_OPTIMIZER_DASHBOARD_SELFHEAL") == "1":
        return False  # this is that build, and it has no page
    from . import dashboard_publish
    if facade._dashboard_selfheal_inflight() or dashboard_publish.queued(facade):
        return True
    marker = facade.SNAPSHOT_DIR / facade._DASHBOARD_HEAL_LOCK_NAME
    try:  # started, but not at its lock yet
        fresh = time.time() - marker.stat().st_mtime <= facade._DASHBOARD_HEAL_LOCK_STALE_SECONDS
        return fresh and facade._pid_is_running(int(marker.read_text(encoding="ascii")))
    except (OSError, ValueError):
        return False


def _report_running(facade):
    from . import report_work
    with report_work.single_flight(facade.SNAPSHOT_DIR) as held:
        return not held


def note_hook_bounded(args):
    """One stderr line when this run is bounded as a hook.

    A piped-stdin invocation (an agent's shell tool, a runner script) is
    indistinguishable from a real hook, so the 20s budget can kill a heavy
    rebuild and the run exits 1 with no explanation -- the "dashboard
    quietly skips itself" report. Real hook launchers pass --quiet, so
    gating on it keeps hook logs clean while every non-quiet bounded run
    says why and names the --user escape hatch. stderr only: stdout stays
    clean for the `Dashboard:` line consumers parse.
    """
    facade = _compat.facade()
    if "--quiet" in args or "-q" in args:
        return
    print(
        "[Token Optimizer] dashboard: stdin is not a terminal, so this run "
        "is treated as a hook and the rebuild is capped at a "
        f"{facade._dashboard_hook_budget_seconds():g}s budget; it "
        "may be killed before it finishes or opens. Pass --user to force "
        "an interactive run.",
        file=facade.sys.stderr,
    )
