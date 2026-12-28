"""Newer models for a price table, so the tests can prove that a release of one changes nothing they check.

`newest_claude` is the tests' own reading of "the newest model": no test may write that name down.
`plant` does to a copy of the repo what the daily price refresh does on the day new models ship.
Every planted model costs 1.5 times its predecessor. At the same price, a test that quietly means
the predecessor would still pass (5.6 cost the same as 5.5, which hid several).
"""
import importlib.util
import json
import re
import shutil
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PRICES = "skills/token-optimizer/pricing/prices.json"
CLAUDE_FAMILIES = ("fable", "mythos", "opus", "sonnet", "haiku")
_GENERATION = re.compile(r"([a-z]+)_(\d+)(?:_(\d+))?")


def generation(key):
    """("opus", (5, 6)) for "opus_5_6", or None for a family card."""
    m = _GENERATION.fullmatch(key)
    return (m.group(1), (int(m.group(2)), int(m.group(3) or 0))) if m else None


def newest_claude(family, cards=None):
    """(model id, card key) of the newest generation in the shipped table, or in `cards`."""
    if cards is None:
        cards = json.loads((REPO / PRICES).read_text(encoding="utf-8"))["anthropic"]
    key = max((k for k in cards if (generation(k) or ("",))[0] == family), key=lambda k: generation(k)[1])
    return "claude-" + key.replace("_", "-"), key


def _dearer(card):
    return {field: round(rate * 1.5, 6) for field, rate in card.items()}


def _next_foreign(table, pattern):
    """(newest id, the id one minor version later) among the ids that `pattern` matches."""
    found = [(int(m.group(1)), int(m.group(2) or 0), key) for key in table for m in [re.fullmatch(pattern, key)] if m]
    major, minor, key = max(found)
    m = re.fullmatch(pattern, key)
    end = m.end(2) if m.group(2) else m.end(1)
    return key, f"{key[:m.start(1)]}{major}.{minor + 1}{key[end:]}"


def add_newer_models(doc):
    """Add one newer model per Claude family, two GPT and two Gemini models. Returns their names."""
    names = []
    for family in CLAUDE_FAMILIES:
        _, key = newest_claude(family, doc["anthropic"])
        major, minor = generation(key)[1]
        new = f"{family}_{major + 1}" if family == "fable" else f"{family}_{major}_{minor + 1}"
        for section in ("anthropic", "anthropic_long_context"):
            if key in doc[section]:
                doc[section][new] = _dearer(doc[section][key])
        names.append("claude-" + new.replace("_", "-"))
    for section, pattern in (("openai", r"gpt-(\d+)(?:\.(\d+))?-astra"), ("openai", r"gpt-(\d+)(?:\.(\d+))?-sol"),
                             ("gemini", r"gemini-(\d+)(?:\.(\d+))?-neon"), ("gemini", r"gemini-(\d+)(?:\.(\d+))?-flash")):
        old, new = _next_foreign(doc[section], pattern)
        for table in (section, section + "_long_context"):
            if old in doc[table]:
                doc[table][new] = _dearer(doc[table][old])
        names.append(new)
    return names


def write_everywhere(repo, doc):
    """The files a price refresh writes: the table, its two copies, both sources and OpenClaw's build."""
    repo = Path(repo)
    spec = importlib.util.spec_from_file_location("refresh_prices_of_copy", repo / "scripts" / "refresh_prices.py")
    refresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(refresh)
    assert refresh.REPO == repo.resolve() and not refresh.validate(doc)
    refresh.write_outputs(doc)
    for host in ("plugins", "cowork"):
        shutil.copyfile(repo / PRICES, repo / host / "token-optimizer" / PRICES)
    built = repo / "openclaw" / "dist" / "prices.generated.js"
    text = built.read_text(encoding="utf-8")
    for name, body in re.findall(r"^export const (\w+)[^=]*= \{\n(.*?)^\};", refresh.render_ts(doc), re.M | re.S):
        text, count = re.subn(r"(^exports\.%s = \{\n).*?(^\};)" % name, lambda m: m.group(1) + body + m.group(2),
                              text, flags=re.M | re.S)
        assert count == 1, name
    built.write_text(text, encoding="utf-8")


def plant(repo):
    doc = json.loads((Path(repo) / PRICES).read_text(encoding="utf-8"))
    names = add_newer_models(doc)
    write_everywhere(repo, doc)
    return names
