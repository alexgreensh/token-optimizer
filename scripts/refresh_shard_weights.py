#!/usr/bin/env python3
"""Fold per-file test times from CI into tests/shard_weights.json.

Every pytest cell in tests.yml writes shard-times.json (TO_SHARD_TIMES) and uploads
it as an artifact. Download one run's artifacts and fold them in:

    gh run download <run-id> -p 'shard-times-*' -D .scratch-weights
    python3 scripts/refresh_shard_weights.py .scratch-weights

Each file's weight is its median time across the cells that ran it. Windows cells
go to tests/shard_weights_windows.json and the rest to tests/shard_weights.json,
because some files run several times slower on Windows. Files that no longer exist
are dropped.
"""
import json
import statistics
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUTPUTS = {False: REPO / "tests" / "shard_weights.json", True: REPO / "tests" / "shard_weights_windows.json"}


def fold(src: Path, windows: bool) -> dict:
    times = {}
    for part in sorted(src.rglob("*.json")):
        if ("windows" in part.parent.name.lower()) != windows:
            continue
        for f, t in json.loads(part.read_text(encoding="utf-8")).items():
            times.setdefault(f.replace("\\", "/"), []).append(float(t))
    return {f: round(statistics.median(ts), 2) for f, ts in sorted(times.items()) if (REPO / f).exists()}


def main(argv) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    for windows, out in OUTPUTS.items():
        new = fold(Path(argv[1]), windows)
        if not new:
            print(f"no {'Windows' if windows else 'Linux'} shard-times JSON under {argv[1]}", file=sys.stderr)
            return 1
        out.write_text(json.dumps(new, indent=0, sort_keys=True) + "\n", encoding="utf-8")
        print(f"{out.name}: {len(new)} file weights, {sum(new.values()) / 60:.1f} min total")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
