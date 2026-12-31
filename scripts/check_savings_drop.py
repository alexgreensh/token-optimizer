#!/usr/bin/env python3
"""Stop a release whose savings fell, line by line, on the same real data.

    python3 scripts/check_savings_drop.py --before <released scripts dir> [--after <this tree's>] [--data DIR]
    python3 scripts/check_savings_drop.py ... --explained "line=measured cause"

Both versions count the same private copy of the data folder; the live one is only read.
Fails when a line or the total falls by more than 5%, when a gain turns into a loss, when the
total is $0, and when one losing line eats half of what the others saved. The last one needs
no old version to compare with: the same formula can go wrong as the data changes, which is how
an over-charged line once took a whole month to $0 with every version-to-version check green.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/token-optimizer/scripts"
FALL, SMALL = 0.05, 1.0  # share, and dollars below which a change is noise

COUNT = """
import json, sys
sys.path.insert(0, sys.argv[1])
import measure
from _measure import autocompact_advice
measure._init_trends_db().close()
autocompact_advice.refresh_bookings(measure)
for _ in range(8):  # one pass may leave some of our own costs for the next
    data = measure._dashboard_savings_data(days=30)
    parts = data["action_savings"]
    if not parts.get("costs_pending"):
        break
lines = {name: (row or {}).get("cost_saved_usd") or 0 for name, row in (data.get("by_category") or {}).items() if isinstance(row, dict)}
lines.update(parts["estimates_usd"])  # the amount in the total wins over a row shown elsewhere
lines["repeat reads"] = parts["reread_usd"]
print("RESULT" + json.dumps({"lines": lines, "total": parts["net_total_usd"], "pending": bool(parts.get("costs_pending"))}))
"""


def problems(before, after, explained=()):
    """What has to be explained before this release. Amounts are 30-day dollars."""
    found = []
    pairs = [(name, before["lines"].get(name, 0.0), after["lines"].get(name, 0.0))
             for name in sorted({*before["lines"], *after["lines"]})]
    for name, old, new in pairs + [("total", before["total"], after["total"])]:
        if name in explained:
            continue
        if old > 0 > new:
            found.append(f"{name}: a saving of ${old:,.2f} became a loss of ${-new:,.2f}")
        elif old - new > max(SMALL, FALL * abs(old)):
            found.append(f"{name}: fell from ${old:,.2f} to ${new:,.2f}")
    gains = sum(usd for usd in after["lines"].values() if usd > 0)
    for name, usd in sorted(after["lines"].items()):
        if name not in explained and -usd > max(SMALL, gains / 2):
            found.append(f"{name}: a loss of ${-usd:,.2f} eats at least half of the ${gains:,.2f} the other lines saved")
    if after["total"] <= 0 and "total" not in explained:
        found.append("total: the page would show $0")
    return found


def count(scripts, data):
    """This version's 30-day lines, counted on its own throwaway copy of the data folder."""
    data = Path(data).resolve(strict=True)  # a copied link would still be the live folder
    if any(entry.is_symlink() for entry in data.rglob("*")):
        raise SystemExit("the data folder holds links, so a copy of it could change live files")
    with tempfile.TemporaryDirectory(prefix="to-savings-drop-") as folder:
        copy = Path(folder) / "data"
        # A clone on APFS takes no space; anywhere else this is a plain copy.
        if sys.platform != "darwin" or subprocess.run(["cp", "-cRp", str(data), str(copy)], capture_output=True).returncode:
            shutil.rmtree(copy, ignore_errors=True)
            shutil.copytree(data, copy, symlinks=True)
        env = dict(os.environ, TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(copy), PYTHONDONTWRITEBYTECODE="1")
        run = subprocess.run([sys.executable, "-c", COUNT, str(scripts)], env=env, capture_output=True, text=True, encoding="utf-8")
    result = [line for line in run.stdout.splitlines() if line.startswith("RESULT")]
    if run.returncode or not result:
        raise SystemExit(f"could not count with {scripts}:\n{run.stderr[-2000:]}")
    return json.loads(result[-1][len("RESULT"):])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", default=SCRIPTS, type=Path)
    parser.add_argument("--data", type=Path, default=os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR"))
    parser.add_argument("--explained", action="append", default=[], metavar="LINE=CAUSE")
    opts = parser.parse_args(argv)
    if not opts.data or not (Path(opts.data) / "trends.db").is_file():
        parser.error("--data must name a data folder with a trends.db")
    if opts.before.resolve() == opts.after.resolve():
        parser.error("--before and --after are the same version")
    explained = dict(item.partition("=")[::2] for item in opts.explained)
    if not all(cause.strip() for cause in explained.values()):
        parser.error("--explained needs LINE=CAUSE")
    with ThreadPoolExecutor(2) as pool:
        before, after = pool.map(lambda scripts: count(scripts, Path(opts.data)), (opts.before, opts.after))
    for name in sorted({*before["lines"], *after["lines"]}):
        old, new = before["lines"].get(name, 0.0), after["lines"].get(name, 0.0)
        if abs(old) >= 0.005 or abs(new) >= 0.005:
            print(f"  {name:36} {old:10.2f} -> {new:10.2f}")
    print(f"  {'total':36} {before['total']:10.2f} -> {after['total']:10.2f}")
    found = problems(before, after, explained)
    found += [f"{name} version: our own costs are not counted to the end, so nothing here is final"
              for name, side in (("released", before), ("new", after)) if side["pending"]]
    for line in found:
        print("STOP  " + line)
    print("savings drop: " + (f"{len(found)} to explain" if found else "OK"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
