"""Both dashboard servers give the token and accept changes only from a loopback
peer, and take only a numeric port after a localhost Host or Origin.

The serve command runs for real with a LAN host. Every bind in its process is
tied to loopback, and its data and actions are invented.
"""
import json
import re
import subprocess
import sys
import time

import pytest

from test_daemon_network_rules import PAGE, SCRIPTS, TOKEN, Daemon, start  # noqa: F401
from test_daemon_threading import _free_port

SERVE = r'''
import os, socket, socketserver, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
root, port, host, bind = Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4], socket.socket.bind
socket.socket.bind = lambda self, addr: bind(self, ("127.0.0.1", addr[1]))
accept = socketserver.TCPServer.get_request
def get_request(self):
    sock, addr = accept(self)
    return sock, ((root / "peer").read_text(), addr[1])
socketserver.TCPServer.get_request = get_request
import measure as m
def note(text):
    with open(root / "calls.txt", "a") as out:
        out.write(text + "\n")
m.RUNTIME_DIR = m.SNAPSHOT_DIR = m.CLAUDE_DIR = root
m.DAEMON_TOKEN_PATH, m.TRENDS_DB = root / "daemon-token", root / "trends.db"
m.generate_standalone_dashboard = lambda **kw: note("regenerate") or str(root / "dashboard.html")
m.parse_session_turns = lambda path: note("turns") or []
m._manage_skill = m._manage_mcp = m._manage_codex_skill = m._manage_codex_mcp = lambda *a, **k: note("manage") or True
import feature_switch
feature_switch.save = lambda *a, **k: (note("toggle") or True, "Invented is on.")
m._get_v5_feature_status = dict
m._collect_management_data = dict
m._live_savings_payload = lambda days: {"invented": days}
m.V5_FEATURES = {"invented": {"env_var": "INVENTED_UNSET", "label": "Invented"}}
m._serve_dashboard(str(root / "dashboard.html"), port=port, host=host)
'''
LOCAL_PEERS = ["127.0.0.1", "127.0.0.2", "127.255.255.254", "::1", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1",
               "::ffff:127.8.8.8", "::ffff:7f00:1"]
OTHER_PEERS = ["192.0.2.7", "10.0.0.8", "126.255.255.255", "128.0.0.1", "1.127.0.0", "::ffff:192.0.2.7", "::2",
               "::127.0.0.1", "fe80::1", "2001:db8::1", "::1:0", "127.0.0.1.site.example", "127.site.example",
               "1270.0.0.1", "127.1", "127", "localhost", "", "::1.site.example", "::ffff:127.site.example",
               "::1%en0", "::ffff:127.0.0.1%en0", "::ffff:126.0.0.1", "::ffff:128.0.0.1"]
BAD_PORTS = [":", ":abc", ":80a", ":80@site.example", ":@site.example", ":-1", ":+1", ":8 0", ":80:81",
             ":80.site.example", ":0x50", ":١"]
NAMES = ["localhost", "127.0.0.1", "[::1]"]
POSTS = ["/api/v5/toggle", "/api/skill/archive", "/api/skill/restore", "/api/mcp/disable", "/api/mcp/enable",
         "/api/regenerate", "/api/regenerate/status", "/api/session-turns", "/api/elsewhere"]


def _wire(value):
    return value if value.isascii() else value.encode("utf-8")


class Server:
    """One server of either kind, whose peer address the test chooses."""

    def __init__(self, daemon, peer_file):
        self.daemon, self.peer_file, self.local = daemon, peer_file, daemon.local

    def send(self, *args, peer="127.0.0.1", **kw):
        self.peer_file.write_text(peer)
        return self.daemon.send(*args, **kw)

    def post(self, path="/api/v5/toggle", **kw):
        kw.setdefault("Origin", self.local)
        return self.send("POST", path, body={"name": "invented", "enabled": True}, X_TO_Token=TOKEN, **kw)

    def ran(self):
        return self.daemon.ran()


@pytest.fixture
def server(tmp_path, start):  # noqa: F811
    procs = []

    def boot(kind):
        peer = tmp_path / ("peer-" + kind.replace(".", "-").replace(" ", "-"))
        peer.write_text("127.0.0.1")
        if kind == "daemon":
            return Server(start(peer="@" + str(peer)), peer)
        root, port = tmp_path / "serve", _free_port()
        root.mkdir()
        (root / "dashboard.html").write_text(PAGE)
        (root / "daemon-token").write_text(TOKEN)
        peer = root / "peer"
        peer.write_text("127.0.0.1")
        with open(root / "err.txt", "w") as err:
            proc = subprocess.Popen([sys.executable, "-u", "-c", SERVE, str(SCRIPTS), str(root), str(port), kind.split()[1]],
                                    stdout=err, stderr=err)
        procs.append(proc)
        ready = Server(Daemon(port, root / "calls.txt"), peer)
        deadline = time.time() + 60
        while time.time() < deadline:
            assert proc.poll() is None, (root / "err.txt").read_text()
            try:
                if ready.send("GET", "/__to_ping")[0] == 200:
                    return ready
            except OSError:
                time.sleep(0.05)
        pytest.fail("the serve command did not start")

    yield boot
    for proc in procs:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


BOTH = pytest.mark.parametrize("kind", ["daemon", "serve 0.0.0.0"])
SERVES = pytest.mark.parametrize("kind", ["serve 0.0.0.0", "serve 192.0.2.50"])


@BOTH
def test_the_token_goes_only_to_a_loopback_peer(server, kind):
    s = server(kind)
    for peer in OTHER_PEERS:
        for headers in ({}, {"Origin": s.local}):
            status, _, text = s.send("GET", "/api/token", peer=peer, **headers)
            assert (status, TOKEN in text) == (403, False), peer
    for peer in LOCAL_PEERS:
        status, _, text = s.send("GET", "/api/token", peer=peer)
        assert status == 200 and json.loads(text) == {"token": TOKEN}, peer


@BOTH
@pytest.mark.parametrize("path", POSTS)
def test_a_change_needs_a_loopback_peer(server, kind, path):
    s = server(kind)
    for peer in OTHER_PEERS:
        assert s.post(path, peer=peer)[0] == 403, peer
    assert s.ran() == ""


@BOTH
def test_the_peer_is_checked_before_the_host_and_the_origin(server, kind):
    s = server(kind)
    for headers in ({"host": "site.example"}, {"Origin": "https://site.example"}):
        assert s.post(peer="192.0.2.7", **headers)[0] == 403
    assert s.post(peer="127.0.0.1", host="site.example")[0] == 421


@BOTH
def test_every_loopback_peer_can_make_a_change(server, kind):
    s = server(kind)
    for peer in LOCAL_PEERS:
        status, _, text = s.post(peer=peer)
        assert status == 200 and json.loads(text)["ok"], peer
    assert len(s.ran().splitlines()) == len(LOCAL_PEERS)


@SERVES
def test_the_rule_holds_for_any_serve_host(server, kind):
    s = server(kind)
    assert s.send("GET", "/api/token", peer="192.0.2.7")[0] == 403
    assert s.post(peer="192.0.2.7")[0] == 403
    assert s.ran() == ""


@BOTH
def test_the_token_takes_only_a_numeric_port(server, kind):
    s = server(kind)
    for name in NAMES:
        for port in BAD_PORTS:
            assert s.send("GET", "/api/token", host=_wire(name + port))[0] == 403, name + port
            assert s.send("GET", "/api/token", Origin=_wire("http://" + name + port))[0] == 403, name + port


@BOTH
def test_a_change_takes_only_a_numeric_port(server, kind):
    s = server(kind)
    for name in NAMES:
        for port in BAD_PORTS:
            assert s.post(host=_wire(name + port))[0] == 421, name + port
            assert s.post(Origin=_wire("http://" + name + port))[0] == 403, name + port
    assert s.ran() == ""


def test_the_served_page_takes_only_a_numeric_port(server):
    s = server("serve 0.0.0.0")
    for name in NAMES:
        for port in BAD_PORTS:
            for path in ("/dashboard.html", "/api/savings"):
                assert s.send("GET", path, host=_wire(name + port))[0] == 421, (path, name + port)


@BOTH
def test_the_allowed_origin_takes_only_a_numeric_port(server, kind):
    s = server(kind)
    for name in NAMES:
        for port in BAD_PORTS:
            origin = "http://" + name + port
            for method, path in (("GET", "/api/health"), ("OPTIONS", "/api/v5/toggle")):
                reply = s.send(method, path, Origin=_wire(origin))[1]
                assert reply["Access-Control-Allow-Origin"] in (None, s.local), origin


@BOTH
def test_each_localhost_name_works_for_the_page_the_token_and_a_change(server, kind):
    s = server(kind)
    for name in NAMES:
        host = "%s:%d" % (name, s.daemon.port)
        origin = "http://" + host
        assert s.send("GET", "/dashboard.html", host=host)[2] == PAGE
        status, reply, text = s.send("GET", "/api/token", host=host, Origin=origin)
        assert status == 200 and json.loads(text) == {"token": TOKEN}
        assert reply["Access-Control-Allow-Origin"] == origin
        assert s.send("OPTIONS", "/api/v5/toggle", host=host, Origin=origin)[1]["Access-Control-Allow-Origin"] == origin
        status, reply, _ = s.post(host=host, Origin=origin)
        assert (status, reply["Access-Control-Allow-Origin"]) == (200, origin)


@BOTH
def test_the_editor_companion_request_still_opens_the_page(server, kind):
    s = server(kind)
    status, _, text = s.send("GET", "/token-optimizer", host="localhost:%d" % s.daemon.port)
    assert (status, text) == (200, PAGE) if kind == "daemon" else status == 302


def test_what_another_device_gets_from_the_serve_command_does_not_change(server):
    s = server("serve 0.0.0.0")
    for host, page in ((None, 200), ("192.0.2.50:%d" % s.daemon.port, 421), ("desk.local", 421)):
        def get(path, method="GET"):
            return s.send(method, path, host=host, peer="192.0.2.7")[0]
        assert get("/dashboard.html") == get("/dashboard.html", "HEAD") == get("/api/savings") == page
        assert get("/") == get("/token-optimizer") == 302
        assert get("/api/health") == get("/__to_ping") == 200
        assert get("/elsewhere") == 403


def test_the_page_from_another_device_stays_readable_on_the_daemon(server):
    s = server("daemon")
    assert s.send("GET", "/token-optimizer", peer="192.0.2.7", host="192.0.2.50")[2] == PAGE


@pytest.mark.parametrize("host,url", [("0.0.0.0", "localhost"), ("192.0.2.50", "192.0.2.50")])
def test_the_serve_command_says_where_the_page_opens(server, tmp_path, host, url):
    s = server("serve " + host)
    text = (tmp_path / "serve/err.txt").read_text()
    assert "http://%s:%d/" % (url, s.daemon.port) in text
    assert "only at localhost" in text and "any machine" not in text


def test_the_help_promises_no_remote_access():
    line = next(x for x in (SCRIPTS / "_measure/cli.py").read_text().splitlines() if "--serve --host 0.0.0.0" in x)
    assert re.search(r"only at localhost", line) and "remote" not in line
