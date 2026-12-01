"""In network mode the dashboard page is served only for an accepted Host."""
import os
import socket
import time

import pytest

from test_daemon_network_rules import PAGE, start  # noqa: F401

PAGES = ["/", "/token-optimizer", "/dashboard.html", "/token-optimizer?x=1"]
ACCEPTED = ["localhost", "LOCALHOST", "127.0.0.1", "[::1]", "192.0.2.50", "10.0.0.8", "198.51.100.4", "0.0.0.0",
            "[2001:db8::5]", "[2001:DB8::5]", "[fe80::1]", "[::ffff:192.0.2.5]", "desk", "DESK", "desk.local",
            "Desk.LOCAL", "desk.tail1234.ts.net", "Desk.Tail1234.TS.net", "desk.ts.net"]
REFUSED = ["site.example", "localhost.site.example", "192.0.2.50.site.example", "desk.site.example",
           "desk.local.site.example", "desk.ts.net.site.example", "desks", "other.local", "xdesk.local",
           "ts.net", ".ts.net", "xts.net", "desk.xts.net", "a..ts.net", "-a.ts.net", "a-.ts.net", "a_b.ts.net",
           "localhost.", "desk.", "desk.local.", "desk.tail1234.ts.net.", "192.0.2.50.", ".local",
           "user@localhost", "user@desk", "user:pw@192.0.2.50", "localhost@site.example",
           "192.0.2", "192.0.2.256", "3232235826", "0x7f.0.0.1", "192.0.2.50/24",
           "2001:db8::5", "[2001:db8::5", "2001:db8::5]", "[]", "[::1]x", "[::1].site.example", "[192.0.2.50]",
           "[fe80::1%25en0]", "[fe80::1%en0]", "[site.example]",
           "localhost,site.example", "localhost site.example", "http://localhost", "localhost/", "*", "desK"]
BAD_PORTS = ["localhost:", "localhost:abc", "192.0.2.50:8o", "desk:-1", "desk:+1", "desk: 1", "desk:1:2", "[::1]:",
             "[::1]:x", "desk.ts.net:1.0", "localhost:65536", "localhost:123456", "localhost:١"]


def _encode(host):
    return host.encode("utf-8") if not host.isascii() else host


def _raw(daemon, lines):
    with socket.create_connection(("127.0.0.1", daemon.port), timeout=10) as sock:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return int(sock.makefile("rb").readline().split()[1])


@pytest.mark.parametrize("path", PAGES)
def test_an_accepted_host_gets_the_page(start, path):
    d = start(peer="192.0.2.7")
    for host in ACCEPTED:
        for value in (host, "%s:%d" % (host, d.port)):
            status, _, text = d.send("GET", path, host=value)
            assert (status, text) == (200, PAGE), value
            assert d.send("HEAD", path, host=value)[0] == 200, value


@pytest.mark.parametrize("path", PAGES)
def test_any_other_host_is_refused(start, path):
    d = start()
    for host in REFUSED:
        for value in (host, "%s:%d" % (host, d.port)):
            status, _, text = d.send("GET", path, host=_encode(value))
            assert (status, PAGE in text) == (421, False), value
            assert d.send("HEAD", path, host=_encode(value))[0] == 421, value


def test_a_bad_port_is_refused(start):
    d = start()
    for value in BAD_PORTS:
        assert d.send("GET", "/token-optimizer", host=_encode(value))[0] == 421, value


def test_an_empty_or_missing_host_is_refused(start):
    d = start()
    for value in ("", " ", False):
        assert d.send("GET", "/token-optimizer", host=value)[0] == 421, value
    assert _raw(d, ["GET /token-optimizer HTTP/1.0"]) == 421


def test_a_repeated_host_is_refused(start):
    d = start()
    for pair in (("localhost", "site.example"), ("site.example", "localhost"), ("localhost", "localhost")):
        lines = ["GET /token-optimizer HTTP/1.1"] + ["Host: " + h for h in pair] + ["Connection: close"]
        assert _raw(d, lines) == 421, pair


def test_a_refused_host_starts_no_refresh_and_an_accepted_one_does(start, tmp_path):
    d = start()
    page = next(tmp_path.glob("*/data/dashboard.html"))
    os.utime(page, (time.time() - 3600,) * 2)
    for host in ("site.example", "desk.local.", "", False):
        assert d.send("GET", "/token-optimizer", host=host)[0] == 421
        assert d.send("HEAD", "/token-optimizer", host=host)[0] == 421
    time.sleep(1)
    assert d.ran() == ""
    assert d.send("GET", "/token-optimizer", host="desk.local")[0] == 200
    deadline = time.time() + 20
    while time.time() < deadline and not d.ran():
        time.sleep(0.05)
    assert d.ran() == "dashboard --quiet\n"


@pytest.mark.parametrize("name,good,bad", [
    ("desk.local", ["desk", "desk.local"], ["desk.local.local", "local"]),
    ("Desk.Corp.Example", ["desk", "desk.local"], ["desk.corp.example", "DESK.corp.example", "corp.example", "x.desk.corp.example"]),
    ("desk.", ["desk", "desk.local"], ["desk."]),
    ("", ["localhost"], [".local", "local", "desk"]),
])
def test_the_hostname_is_read_from_this_machine(start, name, good, bad):
    d = start(hostname=name)
    for host in good:
        assert d.send("GET", "/token-optimizer", host=host)[0] == 200, host
    for host in bad:
        assert d.send("GET", "/token-optimizer", host=host)[0] == 421, host


def test_health_and_identity_answer_any_host(start):
    d = start()
    for host in ("site.example", "desk.", "", False):
        assert d.send("GET", "/api/health", host=host)[0] == 200
        assert d.send("GET", "/__to_ping", host=host)[0] == 200


def test_the_default_mode_still_takes_only_localhost(start):
    d = start("127.0.0.1")
    for host in ("192.0.2.50", "desk", "desk.local", "desk.tail1234.ts.net", "site.example"):
        assert d.send("GET", "/token-optimizer", host=host)[0] == 421, host
    for host in ("localhost", "127.0.0.1", "[::1]"):
        assert d.send("GET", "/token-optimizer", host=host)[0] == 200, host


def test_viewing_names_get_no_token_and_no_changes(start):
    d = start()
    for host in ("192.0.2.50", "desk", "desk.local", "desk.tail1234.ts.net"):
        assert d.send("GET", "/api/token", host=host)[0] == 403, host
        assert d.toggle(host=host, Origin="http://" + host)[0] == 421, host
    assert d.ran() == ""
