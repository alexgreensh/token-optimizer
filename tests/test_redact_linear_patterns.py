"""The mysql, sshpass/mariadb/redis-cli and URL userinfo patterns: linear, with the old results.

OLD is a frozen copy of the regexes before they were made linear. Every line here must
redact to the same text with the shipped pattern. All values are invented.
Run: python3 -m pytest tests/test_redact_linear_patterns.py -v
"""
from __future__ import annotations

import os
import re
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "skills", "token-optimizer", "scripts"))

import credential_patterns as cp  # noqa: E402

_VALUE = r"(?!-)(?!\[CREDENTIAL REDACTED:)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"']+)"
OLD = {
    "MySQL password flag": re.compile(r"(?P<keep>\bmysql\s+.*?(?<!\S)(?-i:-p)\s*)" + _VALUE, re.I),
    "CLI password flag (short)": re.compile(
        r"(?P<keep>sshpass\b.*?(?<!\S)(?-i:-p)\s*|redis-cli\b.*?(?<!\S)(?-i:-a)\s+"
        r"|mariadb\b.*?(?<!\S)(?-i:-p)\s*)" + _VALUE, re.I),
    "Database URI": re.compile(
        r"(?:postgres|postgresql|mysql|mongodb|mongodb\+srv|redis)://[^:\s/]+:[^@\s]+@", re.I),
    "HTTP basic auth URL": re.compile(r"https?://[^:\s/@]+:[^@\s]+@", re.I),
}
NEW = {label: pat for label, pat in cp.CREDENTIAL_PATTERNS if label in OLD}

HIDDEN = [
    "mysql -pS3cretWord", "mysql -u root -pS3cretWord db", "MySQL -u root -p S3cretWord", "mysql  -p 'two words'",
    'mysql -h host -p "two words" db', "a mysql b mysql -u x -pS3cretWord", "mysql mysql mysql -pS3cretWord",
    "mysql -p\nS3cretWord", "mysql\n-pS3cretWord", "x=1; mysql -u a -pOne; mysql -u b -pTwo", "mysql -pa\tmysql -pb",
    "mysql -p -p S3cretWord", "mysql -P 3306 -pS3cretWord", "mysql \t  \n -pS3cretWord", "mysql -p mysql -p S3cretWord",
    "sshpass -p S3cretWord ssh host", "sshpass -pS3cretWord ssh host", "SSHPASS -p 'two words' ssh host",
    "sshpass a sshpass b -p S3cretWord", "mariadb -u root -pS3cretWord", "MariaDB -p S3cretWord db",
    "redis-cli -a S3cretWord ping", "redis-cli -h host -a 'two words' ping", "sshpass x redis-cli -a One -p Two",
    "redis-cli x sshpass -p One redis-cli -a Two", "sshpass x redis-cli -a sshpass -p S3cretWord",
    "mariadb q sshpass -pOne; redis-cli -a Two", "sshpass -p\nS3cretWord",
    "postgres://app:S3cret@db/x", "postgresql://app:S3cret@db", "mongodb+srv://app:S3cret@c", "redis://u:p@h redis://v:q@h",
    "mysql://app:S3:cr/et@db", "http://u:p@host/a", "https://u:p:q/r@host", "http://u:http://v:p@host", "HTTPS://U:P@HOST",
]
KEPT = [
    "mysql", "mysql -u root db", "mysql -P 3306", "mysql -p", "mysql -p -u root", "mysqldump -pfoo", "mymysql -pfoo",
    "mysql --port=3306", "mysql x-p foo", "mysql\nfoo\n-p x", "use mysql here\nthen run -p x", 'mysql -p "open',
    "sshpass", "sshpass -P prompt ssh host", "sshpass -p", "sshpass -p -v", "sshpassx -p word", "ssh -p 22 host",
    "redis-cli -a", "redis-cli -A word", "redis-cli -aword", "docker run -p 80:80", "mariadb\n-p word",
    "sshpass -p [CREDENTIAL REDACTED: x]", "redis-cli -p 6379 ping",
    "http://host/path", "http://host:80/path", "http://u:p host", "https://u:p", "redis://host:6379/0", "http://u:@host",
    "postgres://host/x@y", "ftp://u:p@host",
]


def _old(label, text):
    return OLD[label].sub(lambda m: (m.groupdict().get("keep") or "") + "#", text)


def _new(label, text):
    return NEW[label].sub(lambda m: (m.groupdict().get("keep") or "") + "#", text)


def test_the_table_is_big_enough_and_every_pattern_is_there():
    assert len(HIDDEN) + len(KEPT) >= 40 and set(NEW) == set(OLD)


@pytest.mark.parametrize("text", HIDDEN + KEPT, ids=range(len(HIDDEN) + len(KEPT)))
@pytest.mark.parametrize("label", OLD)
def test_same_result_as_the_old_pattern(label, text):
    for line in (text, "x " + text + " y", text + "\n" + text):
        assert _new(label, line) == _old(label, line)
        assert [m.span() for m in NEW[label].finditer(line)] == [m.span() for m in OLD[label].finditer(line)]
        assert bool(NEW[label].search(line)) == bool(OLD[label].search(line))


@pytest.mark.parametrize("text", HIDDEN, ids=range(len(HIDDEN)))
def test_every_hidden_line_is_hidden(text):
    assert any(_new(label, text) != text for label in OLD)


@pytest.mark.parametrize("text", KEPT, ids=range(len(KEPT)))
def test_every_kept_line_is_kept(text):
    assert all(_new(label, text) == text for label in OLD)


def test_template_and_count_substitution():
    pat, text = NEW["CLI password flag (short)"], "sshpass -p One; redis-cli -a Two"
    assert pat.sub(r"\g<keep>#", text) == "sshpass -p # redis-cli -a #"
    assert pat.sub(r"\g<keep>#", text, count=1) == "sshpass -p # redis-cli -a Two"
    assert "keep" in pat.groupindex and pat.pattern == OLD["CLI password flag (short)"].pattern


def test_a_placeholder_interior_hides_what_the_whole_match_covered():
    # An interior is replaced match by match, the kept prefix included.
    text = "[CREDENTIAL REDACTED: mysql plainword mysql -pS3cretWord]"
    assert cp.redact_credentials(text) == "[CREDENTIAL REDACTED: MySQL password flag]"


@pytest.mark.parametrize("unit,label", [
    ("mysql x ", "MySQL password flag"), ("sshpass x ", "CLI password flag (short)"),
    ("redis-cli sshpass x ", "CLI password flag (short)"), ("mariadb -p\" ", "CLI password flag (short)"),
    ("http://u:", "HTTP basic auth URL"), ("redis://u:", "Database URI"),
])
def test_one_long_line_is_linear(unit, label):
    # 16 times the text may cost about 16 times the time; the old forms cost 256 times.
    def best(size):
        text, out = unit * (size // len(unit)), []
        for _ in range(3):
            start = time.perf_counter()
            NEW[label].sub("", text)
            out.append(time.perf_counter() - start)
        return min(out)
    assert best(160_000) < 64 * best(10_000) + 0.05


def test_a_flag_already_passed_is_not_reused():
    # One early hit, then names with no flag: each must not rescan the line.
    text = "sshpass -p One " + "sshpass x " * 30_000
    start = time.perf_counter()
    assert NEW["CLI password flag (short)"].sub("#", text).startswith("# sshpass x")
    assert time.perf_counter() - start < 2


def test_a_lean_resume_of_hostile_lines_is_inside_the_hook_budget():
    import path_privacy
    start = time.perf_counter()
    for unit in ("mysql x ", "sshpass x ", "http://u:"):
        for _ in range(16):
            path_privacy.redact_for_cut(unit * 8000, 400)
        path_privacy.redact_for_cut(unit * 8000, 4000)
    # Three resumes' worth of work, well inside one resume's 4 s.
    assert time.perf_counter() - start < 4
