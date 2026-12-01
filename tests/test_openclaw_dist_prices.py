"""The price table OpenClaw ships (dist) must hold the same numbers as its source.

`dist/prices.generated.js` is the file installs run. It is compared with
`src/prices.generated.ts` by parsed values, so a stale build cannot pass and
formatting cannot fail it.
"""
import re
from pathlib import Path

OPENCLAW = Path(__file__).resolve().parent.parent / "openclaw"
TABLE_RE = re.compile(r"^(?:export const|exports\.)\s*(GENERATED_\w+)(?::[^=]*)?\s*=\s*\{\n(.*?)^\};", re.M | re.S)
ENTRY_RE = re.compile(r'^\s*"([^"]+)":\s*(.+?),?\s*$', re.M)
FIELD_RE = re.compile(r'(\w+):\s*(?:"([^"]*)"|([\d.eE+-]+)(?:\s*/\s*([\d.eE+-]+))?)')


def tables(path):
    out = {}
    for name, body in TABLE_RE.findall(path.read_text(encoding="utf-8")):
        out[name] = {key: [(f, s if s else float(n) / float(d or 1)) for f, s, n, d in FIELD_RE.findall(value)]
                     for key, value in ENTRY_RE.findall(body)}
    return out


def test_the_parser_reads_every_table_in_source():
    path = OPENCLAW / "src" / "prices.generated.ts"
    src, text = tables(path), path.read_text(encoding="utf-8")
    assert set(src) == set(re.findall(r"^export const (GENERATED_\w+)", text, re.M))
    assert all(src.values()) and all(v for t in src.values() for v in t.values())
    # One entry per quoted key line: nothing silently skipped.
    assert sum(len(t) for t in src.values()) == len(re.findall(r'^  "[^"]+":', text, re.M))


def test_dist_price_tables_equal_the_source():
    src = tables(OPENCLAW / "src" / "prices.generated.ts")
    dist = tables(OPENCLAW / "dist" / "prices.generated.js")
    assert set(dist) == set(src), "openclaw/dist is stale: rebuild it (cd openclaw && npm run build)"
    for name in src:
        wrong = sorted(k for k in src[name].keys() | dist[name].keys() if src[name].get(k) != dist[name].get(k))
        assert not wrong, f"openclaw/dist is stale: {name} differs for {wrong}; rebuild it"
