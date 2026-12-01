"""One UTC billing day for a request stamp on every Python and in TypeScript.

datetime.fromisoformat reads "-0200", "z" and odd fraction lengths on 3.11+ but
not on 3.9/3.10, and Date.parse rolls "2026-02-30" over to March. Both sides now
use one grammar; tests/fixtures/utc_day_stamps.json holds invented stamps and the
day each must name. Each interpreter found on PATH (python3.9 ... python3.13) and
node on the shipped openclaw/dist must agree with the table.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
TABLE = json.loads((REPO / "tests" / "fixtures" / "utc_day_stamps.json").read_text(encoding="utf-8"))["stamps"]
PROBE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from _measure import dated_cards\n"
    "stamps = json.loads(sys.stdin.read())\n"
    "print(json.dumps([[dated_cards.utc_day(s), dated_cards.day_of(s) is None] for s in stamps]))\n"
)


def _pythons():
    found = {sys.executable}
    for minor in range(9, 14):
        path = shutil.which(f"python3.{minor}")
        if path:
            found.add(path)
    return sorted(found)


@pytest.mark.parametrize("python", _pythons())
def test_every_python_names_the_same_day(python):
    out = subprocess.run([python, "-I", "-c", PROBE, str(SCRIPTS)], input=json.dumps([s for s, _ in TABLE]),
                         capture_output=True, text=True, timeout=60, check=True)
    got = json.loads(out.stdout)
    wrong = [(s, want, day) for (s, want), (day, _none) in zip(TABLE, got) if day != want]
    assert not wrong, f"{python}: {wrong}"
    # The local day exists exactly when the UTC day does, except within a day of
    # year 9999, where Windows has no local time.
    edge = [bool(want) and want.startswith("9999") for _s, want in TABLE]
    assert [none for (_day, none), far in zip(got, edge) if not far] == [
        want is None for (_s, want), far in zip(TABLE, edge) if not far]


def test_openclaw_names_the_same_day():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = ("const {utcDay} = require(process.argv[1]);"
              "let s = ''; process.stdin.on('data', (d) => s += d).on('end', () =>"
              " console.log(JSON.stringify(JSON.parse(s).map(utcDay))));")
    out = subprocess.run([node, "-e", script, str(REPO / "openclaw" / "dist" / "pricing.js")],
                         input=json.dumps([s for s, _ in TABLE]), capture_output=True, text=True, timeout=60, check=True)
    got = json.loads(out.stdout)
    wrong = [(s, want, day) for (s, want), day in zip(TABLE, got) if day != want]
    assert not wrong, wrong
