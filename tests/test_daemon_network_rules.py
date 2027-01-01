"""The dashboard daemon applies one Host, Origin and CORS rule in both modes.

Starts the real generated daemon with the LAN host set. Only its socket is
tied to loopback, and the data directory is invented.
"""
import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_daemon_threading import _free_port

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))

TOKEN = "invented-token"
PAGE = "<html>invented page</html>"
FAKE_MEASURE = """import json, pathlib, sys
pathlib.Path(__file__).with_name('calls.txt').open('a').write(' '.join(sys.argv[1:]) + chr(10))
print(json.dumps({'ok': True, 'v5_features': {}}))
"""
BIND = "_DaemonServer((HOST, PORT), Handler)"
PEER_SERVER = """
    class _PeerServer(_DaemonServer):
        def get_request(self):
            sock, addr = super().get_request()
            peer = os.environ["TEST_PEER"]
            return sock, (open(peer[1:]).read() if peer[0] == "@" else peer, addr[1])

"""


class Daemon:
    def __init__(self, port, calls):
        self.port, self.calls = port, calls
        self.local = "http://localhost:%d" % port

    def send(self, *args, **kw):
        """One request; returns status, headers and text. host=False sends none.

        A refused request is answered before its body is read, and Windows may
        then drop the connection before the answer arrives: ask again."""
        for _ in range(3):
            try:
                return self._send(*args, **kw)
            except (ConnectionAbortedError, ConnectionResetError):
                if os.name != "nt":
                    raise
        return self._send(*args, **kw)

    def _send(self, method, path, host=None, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            if host is not False:
                conn.putheader("Host", "localhost:%d" % self.port if host is None else host)
            data = json.dumps(body).encode() if body is not None else b""
            if data:
                conn.putheader("Content-Length", str(len(data)))
            for name, value in headers.items():
                conn.putheader(name.replace("_", "-"), value)
            conn.endheaders(data)
            reply = conn.getresponse()
            return reply.status, reply.headers, reply.read().decode()
        finally:
            conn.close()

    def toggle(self, **kw):
        return self.send("POST", "/api/v5/toggle", body={"name": "invented", "enabled": True},
                         X_TO_Token=TOKEN, **kw)

    def ran(self):
        return self.calls.read_text() if self.calls.exists() else ""


@pytest.fixture
def start(tmp_path, monkeypatch):
    import measure
    running = []

    def boot(host="0.0.0.0", peer=None, hostname="desk"):
        root = tmp_path / ("d%d" % len(running))
        fake = root / "install/invented/token-optimizer/9.9.9/skills/token-optimizer/scripts/measure.py"
        fake.parent.mkdir(parents=True)
        fake.write_text(FAKE_MEASURE)
        data, port = root / "data", _free_port()
        (data / "logs").mkdir(parents=True)
        (data / "dashboard.html").write_text(PAGE)
        (data / "daemon-token").write_text(TOKEN)
        (data / "dashboard-host").write_text(host)
        for name, value in {"DASHBOARD_PATH": data / "dashboard.html", "DAEMON_TOKEN_PATH": data / "daemon-token",
                            "DAEMON_HOST_PATH": data / "dashboard-host", "DAEMON_LOG_DIR": data / "logs",
                            "DAEMON_THRASH_BREADCRUMB": data / ".thrash", "DAEMON_PORT": port,
                            "__file__": str(fake)}.items():
            monkeypatch.setattr(measure, name, value)
        src = measure._generate_daemon_script()
        assert src.count(BIND) == 1
        assert port not in (24842, 24843, 24844, 24845, 24846, 24847, 24848)
        if peer:
            src = src.replace("    with " + BIND, PEER_SERVER + "    with " + BIND.replace("_Daemon", "_Peer"))
            src = src.replace("_PeerServer((HOST, PORT)", '_PeerServer(("127.0.0.1", PORT)')
        src = src.replace(BIND, '_DaemonServer(("127.0.0.1", PORT), Handler)')
        assert "((HOST, PORT)" not in src
        script = root / "daemon.py"
        script.write_text("import os, socket\nsocket.gethostname = lambda: os.environ['TEST_NAME']\n" + src)
        env = {k: v for k, v in os.environ.items()
               if k not in ("TOKEN_OPTIMIZER_DASHBOARD_HOST", "TOKEN_OPTIMIZER_HOST")}
        env["HOME"] = env["USERPROFILE"] = str(root)
        env["TEST_NAME"] = hostname
        if peer:
            env["TEST_PEER"] = peer
        with open(root / "err.txt", "w") as err:
            proc = subprocess.Popen([sys.executable, str(script)], env=env, stdout=err, stderr=err)
        running.append(proc)
        daemon = Daemon(port, fake.with_name("calls.txt"))
        deadline = time.time() + 30
        while time.time() < deadline:
            assert proc.poll() is None, (root / "err.txt").read_text()
            try:
                if daemon.send("GET", "/__to_ping")[0] == 200:
                    return daemon
            except OSError:
                time.sleep(0.05)
        pytest.fail("the daemon did not start")

    yield boot
    for proc in running:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


MODES = ["0.0.0.0", "127.0.0.1"]
NOT_LOCAL_ORIGINS = ["https://site.example", "http://localhost.site.example", "http://127.0.0.1.site.example",
                     "http://192.0.2.7:24842", "null"]
NOT_LOCAL_HOSTS = ["site.example", "192.0.2.7:24842", "localhost.site.example", "[::1].site.example", "", False]
LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"]


@pytest.mark.parametrize("mode", MODES)
def test_token_needs_no_origin_or_a_local_one(start, mode):
    d = start(mode)
    for origin in NOT_LOCAL_ORIGINS:
        status, _, text = d.send("GET", "/api/token", Origin=origin)
        assert (status, TOKEN in text) == (403, False), origin


@pytest.mark.parametrize("mode", MODES)
def test_token_needs_a_local_host(start, mode):
    d = start(mode)
    for host in NOT_LOCAL_HOSTS:
        for headers in ({}, {"Origin": d.local}):
            status, _, text = d.send("GET", "/api/token", host=host, **headers)
            assert (status, TOKEN in text) == (403, False), (host, headers)


@pytest.mark.parametrize("mode", MODES)
def test_token_is_given_to_a_page_on_this_machine(start, mode):
    d = start(mode)
    for name in LOCAL_HOSTS:
        host = "%s:%d" % (name, d.port)
        for headers in ({}, {"Origin": "http://" + host}):
            status, _, text = d.send("GET", "/api/token", host=host, **headers)
            assert status == 200 and json.loads(text) == {"token": TOKEN}, (host, headers)


@pytest.mark.parametrize("mode", MODES)
def test_head_follows_the_token_rule(start, mode):
    d = start(mode)
    assert d.send("HEAD", "/api/token", Origin="https://site.example")[0] == 403
    assert d.send("HEAD", "/api/token", host="site.example")[0] == 403


@pytest.mark.parametrize("mode", MODES)
def test_post_needs_a_local_origin(start, mode):
    d = start(mode)
    for origin in NOT_LOCAL_ORIGINS:
        assert d.toggle(Origin=origin)[0] == 403, origin
    assert d.toggle()[0] == 403
    assert d.ran() == ""


@pytest.mark.parametrize("mode", MODES)
def test_post_needs_a_local_host(start, mode):
    d = start(mode)
    for host in NOT_LOCAL_HOSTS:
        assert d.toggle(host=host, Origin=d.local)[0] == 421, host
    assert d.ran() == ""


@pytest.mark.parametrize("path", ["/api/skill/archive", "/api/skill/restore", "/api/mcp/disable", "/api/mcp/enable",
                                  "/api/regenerate", "/api/regenerate/status"])
@pytest.mark.parametrize("mode", MODES)
def test_every_post_path_follows_both_rules(start, mode, path):
    d = start(mode)
    call = dict(body={"name": "invented"}, X_TO_Token=TOKEN)
    assert d.send("POST", path, Origin="https://site.example", **call)[0] == 403
    assert d.send("POST", path, host="site.example", Origin=d.local, **call)[0] == 421
    time.sleep(0.2)
    assert d.ran() == ""


@pytest.mark.parametrize("mode", MODES)
def test_toggles_work_from_a_page_on_this_machine(start, mode):
    d = start(mode)
    for name in LOCAL_HOSTS:
        host = "%s:%d" % (name, d.port)
        status, _, text = d.toggle(host=host, Origin="http://" + host)
        assert status == 200 and json.loads(text)["ok"], host
    assert d.ran().count("v5 enable invented --json") == len(LOCAL_HOSTS)
    status, _, _ = d.send("POST", "/api/mcp/disable", body={"name": "invented"}, X_TO_Token=TOKEN, Origin=d.local)
    assert status == 200 and "api-manage mcp/disable invented" in d.ran()


@pytest.mark.parametrize("mode", MODES)
def test_post_still_needs_the_token(start, mode):
    d = start(mode)
    call = dict(body={"name": "invented"}, Origin=d.local)
    assert d.send("POST", "/api/v5/toggle", X_TO_Token="wrong", **call)[0] == 403
    assert d.send("POST", "/api/v5/toggle", **call)[0] == 403
    assert d.ran() == ""


REPLIES = [("GET", "/api/health"), ("GET", "/api/token"), ("HEAD", "/api/health"), ("OPTIONS", "/api/v5/toggle"),
           ("OPTIONS", "/api/token"), ("POST", "/api/v5/toggle"), ("GET", "/__to_ping"), ("GET", "/token-optimizer"),
           ("GET", "/elsewhere"), ("PUT", "/api/token")]


@pytest.mark.parametrize("method,path", REPLIES)
@pytest.mark.parametrize("mode", MODES)
def test_allowed_origin_is_never_a_foreign_one_or_any(start, mode, method, path):
    d = start(mode)
    for origin in NOT_LOCAL_ORIGINS + [None]:
        headers = {"Origin": origin} if origin else {}
        for host in (None, "192.0.2.7:%d" % d.port):
            _, reply, _ = d.send(method, path, host=host, **headers)
            assert set(reply.get_all("Access-Control-Allow-Origin") or []) <= {d.local}, (origin, host)


@pytest.mark.parametrize("mode", MODES)
def test_a_local_origin_is_still_allowed(start, mode):
    d = start(mode)
    other = "http://127.0.0.1:%d" % d.port
    for method, path in (("GET", "/api/health"), ("OPTIONS", "/api/v5/toggle")):
        assert d.send(method, path, Origin=other)[1]["Access-Control-Allow-Origin"] == other


def test_another_device_can_still_view_the_dashboard(start):
    d = start("0.0.0.0", peer="192.0.2.7")
    host = "192.0.2.50:%d" % d.port
    for path in ("/", "/token-optimizer", "/dashboard.html"):
        status, _, text = d.send("GET", path, host=host)
        assert (status, text) == (200, PAGE), path
    assert d.send("GET", "/token-optimizer", host="desk.local:%d" % d.port)[0] == 200
    assert d.send("HEAD", "/token-optimizer", host=host)[0] == 200
    assert json.loads(d.send("GET", "/api/health", host=host)[2])["ok"] is True
    assert d.send("GET", "/__to_ping", host=host)[0] == 200


def test_another_device_is_refused_the_token(start):
    d = start("0.0.0.0", peer="192.0.2.7")
    for host in (None, "192.0.2.50:%d" % d.port):
        for headers in ({}, {"Origin": d.local}):
            status, _, text = d.send("GET", "/api/token", host=host, **headers)
            assert (status, TOKEN in text) == (403, False)


def test_a_file_origin_is_not_treated_more_openly_in_network_mode(start):
    results = []
    for mode in MODES:
        d = start(mode)
        results.append((d.send("GET", "/api/token", Origin="file://")[0], d.toggle(Origin="file://")[0]))
    assert results[0] == results[1] == (200, 200)
