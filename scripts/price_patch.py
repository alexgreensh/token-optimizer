#!/usr/bin/env python3
"""Gate on the price patch that the refresh-prices workflow passes between jobs.

    price_patch.py verify --sha256 HEX prices.patch   # the patch is the one the build packed
    price_patch.py check  --sha256 HEX prices.patch   # ...and only edits the price files
    price_patch.py decide --sha256 HEX prices.patch   # prints 10 (release) or 3 (review)
    price_patch.py staged-release --sha256 HEX        # what publish is about to commit
    price_patch.py staged-review  --sha256 HEX
    price_patch.py dist-hash                          # openclaw/dist as it stands in the index

The patch comes from a job that fetched external feeds and ran a package build.
Run this from the checkout of the trusted commit, BEFORE the patch is applied.
The hash catches a patch changed after it was packed; the path list is what
stops a bad build, which could pack and hash anything. Exit 1 on any doubt.

`check` applies the patch to a throwaway index, never to the tree or the real
index, and then reads the result: every difference must be an edit (no add,
delete, rename, symlink or mode change) of an allowed path. The prices must pass
refresh_prices.validate, carry exactly the committed dated cards, be the same
bytes in the three payloads, and render byte for byte to both
prices.generated.ts, so a price file cannot carry code. It does not look inside
openclaw/dist (.js, .d.ts, maps).

`decide` repeats refresh_prices' guard and history alarms on the trusted HEAD
prices against the checked patch, so the publish job, not the job that fetched
the feeds, decides whether a change may ship without review.

`staged-*` reads the real index after `git add -A`: the same rule, against the
exact list of files a price release (or a review PR) may change. Then the staged
openclaw/dist must be, file for file and byte for byte, what the `dist` job built
from the checked source in a job that cannot write. A locked compiler that is
itself bad would fool both builds: NOT covered.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
_PRICES = "skills/token-optimizer/pricing/prices.json"
_DIST = "openclaw/dist/prices.generated"
_COPIES = (_PRICES, f"plugins/token-optimizer/{_PRICES}", f"cowork/token-optimizer/{_PRICES}")
_TS = ("openclaw/src/prices.generated.ts", "opencode/src/prices.generated.ts")
ALLOWED = {
    *_COPIES, *_TS,
    f"{_DIST}.js", f"{_DIST}.js.map", f"{_DIST}.d.ts", f"{_DIST}.d.ts.map",
}

# What scripts/bump_patch_version.py and the mirror sync rewrite for a release.
RELEASE = ALLOWED | {
    ".claude-plugin/marketplace.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json",
    "cowork/token-optimizer/.claude-plugin/plugin.json", "plugins/token-optimizer/.codex-plugin/plugin.json",
    "CHANGELOG.md", "package.json",
    "openclaw/src/dashboard.ts", "openclaw/dist/dashboard.js",
    "openclaw/dist/dashboard.js.map",  # the rebuild shifts it when the version string changes length
    "opencode/src/dashboard/generator.ts",
}


def refuse(why: str) -> int:
    print(f"::error::price patch refused: {why}", file=sys.stderr)
    return 1


def verify(path: str, want: str) -> str | None:
    if not re.fullmatch(r"[0-9a-f]{64}", want or ""):
        return "no valid sha256 from the build job"
    with open(path, "rb") as fh:
        got = hashlib.sha256(fh.read()).hexdigest()
    return None if got == want else f"sha256 {got} is not the packed {want}"


def check_paths(path: str, then=None) -> str | None:
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))

        def git(*args):
            return subprocess.run(["git", *args], env=env, capture_output=True)

        if git("read-tree", "HEAD").returncode:
            return "could not read HEAD"
        res = git("apply", "--cached", "--", os.path.abspath(path))
        if res.returncode:
            return f"it does not apply: {res.stderr.decode(errors='replace').strip()[:300]}"
        show = lambda name: git("show", f":{name}")  # noqa: E731
        return plain_edits(git, ALLOWED) or check_rendered(show) or (then(show) if then else None)


def _refresh_prices():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "refresh_prices.py")
    spec = importlib.util.spec_from_file_location("refresh_prices", path)
    prices = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prices)
    return prices


def decide(show) -> str | None:
    """Print 10 when the change may ship unreviewed, else 3 with the reasons on stderr."""
    head, new = index_git("show", f"HEAD:{_PRICES}"), show(_PRICES)
    if head.returncode or new.returncode:
        return "could not read the trusted or the proposed prices"
    prices = _refresh_prices()
    old, doc = json.loads(head.stdout), json.loads(new.stdout)
    alarms = prices.guard(old, doc) + prices.history_alarms(old, doc)
    for alarm in alarms:
        print(f"::warning::price change needs review: {alarm}", file=sys.stderr)
    print(3 if alarms else 10)
    return None


def plain_edits(git, allowed) -> str | None:
    """Every difference between HEAD and the index is an edit of an allowed file."""
    res = git("diff-index", "--cached", "--raw", "-z", "--no-renames", "HEAD")
    if res.returncode:
        return "could not read the result"
    fields = res.stdout.decode("utf-8", "surrogateescape").split("\0")[:-1]
    if not fields:
        return "it changes nothing"
    for meta, name in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, _, _, status = meta.lstrip(":").split(" ")
        if status != "M" or (old_mode, new_mode) != ("100644", "100644"):
            return f"{name!r} is not a plain edit ({status} {old_mode} to {new_mode})"
        if name not in allowed:
            return f"{name!r} is not on the list of files this step may change"
    return None


def check_rendered(show) -> str | None:
    """The patched tables are exactly what refresh_prices renders from the patched prices."""
    blobs = {}
    for name in (*_COPIES, *_TS):
        res = show(name)
        if res.returncode:
            return f"{name} is missing"
        blobs[name] = res.stdout
    for name in _COPIES[1:]:
        if blobs[name] != blobs[_PRICES]:
            return f"{name} and {_PRICES} differ"
    prices = _refresh_prices()
    try:
        doc = json.loads(blobs[_PRICES])
        # Values first: the renderer writes them into code as they are.
        errors = prices.validate(doc)
        if not errors and json.dumps(doc["dated"]) != json.dumps(prices.DATED_CARDS):
            errors = ["the dated cards are not the committed ones"]
        text = "" if errors else prices.render_ts(doc)
    except Exception as exc:  # any surprise in the document is a refusal
        errors = [f"unreadable prices: {exc!r}"]
    if errors:
        return "; ".join(errors)[:300]
    for name in _TS:
        if blobs[name] != text.encode("utf-8"):
            return f"{name} is not what the prices render to"
    return None


def index_git(*args):
    return subprocess.run(["git", *args], capture_output=True)


def dist_hash() -> str:
    """One sha256 over mode, name and bytes of every staged file under openclaw/dist."""
    res = index_git("ls-files", "-s", "-z", "--", ":(top)openclaw/dist")
    entries = [e for e in res.stdout.split(b"\0") if e]
    if res.returncode or not entries:
        raise ValueError("no openclaw/dist in the index")
    total = hashlib.sha256()
    for entry in sorted(entries, key=lambda e: e.split(b"\t", 1)[1]):
        meta, name = entry.split(b"\t", 1)
        mode, blob, stage = meta.split(b" ")
        data = index_git("cat-file", "blob", blob.decode())
        if data.returncode or stage != b"0":
            raise ValueError(f"unreadable {name!r} in the index")
        total.update(b"%s %s\0%s\n" % (mode, name, hashlib.sha256(data.stdout).hexdigest().encode()))
    return total.hexdigest()


def staged(allowed, want) -> str | None:
    if not re.fullmatch(r"[0-9a-f]{64}", want or ""):
        return "no valid openclaw/dist hash from the rebuild"
    why = plain_edits(index_git, allowed)
    if why:
        return why
    got = dist_hash()
    return None if got == want else f"openclaw/dist {got} is not the rebuild {want}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=("verify", "check", "decide", "staged-release", "staged-review", "dist-hash"))
    ap.add_argument("--sha256")
    ap.add_argument("patch", nargs="?")
    args = ap.parse_intermixed_args(argv)  # before 3.12 parse_args drops a path that follows --sha256
    try:
        if args.command == "dist-hash":
            print(dist_hash())
            return 0
        if args.command.startswith("staged-"):
            why = staged(RELEASE if args.command == "staged-release" else ALLOWED, args.sha256)
        elif args.patch is None:
            why = "no patch given"
        else:
            then = decide if args.command == "decide" else None
            why = verify(args.patch, args.sha256) or (check_paths(args.patch, then) if args.command != "verify" else None)
    except (OSError, ValueError) as exc:
        why = str(exc)
    if why:
        return refuse(why)
    if args.command == "decide":
        return 0
    print(f"price patch {args.command}: OK {args.sha256 or ''}".rstrip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
