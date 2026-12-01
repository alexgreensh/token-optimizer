"""A hidden path breaks neither file-type detection nor the Read hint of a big-file preview.

Secrets are assembled at runtime (push protection scans test files).
Run: python3 -m pytest tests/test_path_privacy_read_hint.py -q
"""
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

AWS = "AKIA" + "Q7ZK3M9XW2PL5RTV"
GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
NAMES = [AWS, GH]


def _clean(text):
    text = str(text).lower()
    assert not [s for s in NAMES if s.lower() in text], "credential leaked: %r" % text


LOCK = json.dumps({"name": "app", "lockfileVersion": 3, "packages": {
    "node_modules/p%d" % n: {"version": "1.0.%d" % n} for n in range(2000)}}, indent=1)
MAP = json.dumps({"version": 3, "file": "app.js", "sources": ["s%d.ts" % n for n in range(4000)], "names": []})
CSS = ".a{color:red}" * 4000
SNAP = "".join("exports[`case %d 1`] = `\n<div>%d</div>\n`;\n\n" % (n, n) for n in range(2500))
TSV = "a\tb\tc\n" + "".join("%d\t%d\t%d\n" % (n, n, n) for n in range(4000))
GEN = "".join("generated line %d of the output file here\n" % n for n in range(2000))
PLAIN_LOCK = "".join("pkg-%d = 1.0.%d some resolved entry text\n" % (n, n) for n in range(2000))
BUILDS = [("lockfile", ".json", LOCK, "lockfileVersion=3"), 
          ("lockfile", ".lock", PLAIN_LOCK, "Shape: format="), ("minified", ".map", MAP, "SourceMap v3"),
          ("minified", ".min.css", CSS, "minified CSS"), ("generated", ".snap", SNAP, "exports"),
          ("csv", ".tsv", TSV, "TSV (tab)"), ("generated", ".out", GEN, "generated file (")]


def _preview(path, kind, text):
    import big_noncode_read
    result = big_noncode_read.build_big_noncode_preview(path, text, kind=kind)
    assert result is not None
    return result


@pytest.mark.parametrize("name", NAMES + ["app"])
@pytest.mark.parametrize("kind,ext,text,proof", BUILDS, ids=[b[0] + b[1] for b in BUILDS])
def test_big_file_preview_detects_by_the_real_name(name, kind, ext, text, proof):
    result = _preview("/x/" + name + ext, kind, text)
    assert proof in json.dumps(result)
    _clean(result)


@pytest.mark.parametrize("kind,ext,text,proof", BUILDS, ids=[b[0] + b[1] for b in BUILDS])
def test_detection_and_hint_hold_when_the_redactor_is_missing(monkeypatch, kind, ext, text, proof):
    monkeypatch.setitem(sys.modules, "credential_patterns", None)
    result = _preview("/x/app" + ext, kind, text)
    assert proof in json.dumps(result)
    assert "file_path=" not in json.dumps(result)


@pytest.mark.parametrize("path", ["/x/%s/app.log" % AWS, "/x/%s.log" % GH])
def test_a_hidden_path_never_becomes_a_read_argument(path):
    log = "".join("2026-12-01 10:00:%02d INFO request %d done\n" % (n % 60, n) for n in range(4000))
    shown = json.dumps(_preview(path, "log", log))
    _clean(shown)
    assert "file_path=" not in shown and "call Read on this file with offset=" in shown
    assert "limit=200" in shown


@pytest.mark.parametrize("name", ["Cargo.lock", "uv.lock", "poetry.lock"])
def test_a_fixed_lockfile_name_is_shown_even_without_the_redactor(monkeypatch, name):
    monkeypatch.setitem(sys.modules, "credential_patterns", None)
    text = "".join('[[package]]\nname = "p%d"\nversion = "1.0.%d"\n\n' % (n, n) for n in range(1500))
    # one [[package]] block per n in range(1500) = 1,500 packages
    assert "format=%s, packages=1,500" % name.lower() in _preview("/x/" + name, "lockfile", text)["context"]


@pytest.mark.parametrize("name", ['say "hi".txt', 'C:\\Users\\dev\\notes.txt', 'two\nlines.txt', 'back\\"quote.txt'])
def test_read_hint_quotes_a_visible_path_as_one_string(name):
    import re
    from path_privacy import read_hint
    hint = read_hint(name, 400)
    args = re.findall(r'file_path=("(?:[^"\\]|\\.)*")', hint)
    assert len(args) == 2 and all(json.loads(arg) == name for arg in args)
    # Two hint lines, however many line breaks the name holds.
    assert "offset=400, limit=200" in hint and hint.count("\n") == 1
