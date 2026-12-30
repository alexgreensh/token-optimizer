#!/usr/bin/env python3
"""Every piece of saved state must be on a state-machine map, and every map must hold together.

docs/state-machines/README.md promises a map for all state one hook leaves for the next.
Nothing checked that, and half the database tables were missing from it. This does:

  1. Each SQLite table and each state file named in the code appears, in backticks, in a map.
  2. Each map has the sections a reader needs and a state diagram.
  3. In each diagram, every state can be reached and has a way out (an arrow on, or to [*]).
  4. Each map is in the README's inventory, and each test a map names exists.
  5. DEFECTS.md has no open defect.

A computed name (f"hint-{sid}.json") counts as `hint-*.json`; a map writes it with `<sid>`, `*` or
an example. A state file without one of the endings in _FILE cannot be seen here.

A name that belongs to somebody else (package.json, a host's own file) goes in NOT_OURS,
with the reason as its group. Usage: python3 scripts/check_state_maps.py [--map NAME.md]   Exit 1 on a gap.
"""
from __future__ import annotations

import ast
import fnmatch
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAPS = Path("docs/state-machines")
PYTHON = ("skills/token-optimizer/scripts", "skills/fleet-auditor/scripts", "hooks")
TYPESCRIPT = ("opencode/src", "openclaw/src", "pi", "desktop/token-optimizer-desktop")
SECTIONS = ("Overview & Storage", "States", "Transitions", "State Diagram", "Invariants",
            "Concurrency Behavior", "Lifecycle Events", "Recovery")
NOT_OURS = {
    "a project's own files, which we only recognise": """
        .config.json .eslintrc.json .mcp.json .prettierrc.json angular.json appsettings.json babel.config.json
        biome.json bun.lock cargo.lock composer.json composer.lock deno.json devcontainer.json extensions.json
        firebase.json flake.lock gemfile.lock jest.config.json jsconfig.json launch.json lerna.json mcp.json
        mix.lock netlify.json npm-shrinkwrap.json nx.json package-lock.json package.json packages.lock.json
        paket.lock pdm.lock pipfile.lock podfile.lock poetry.lock project.json pubspec.lock renovate.json
        shrinkwrap.json tasks.json tsconfig.json turbo.json uv.lock vercel.json workspace.json wrangler.json
        yarn.lock claude.json opencode.json""",
    "a host's own files, which we read": """
        .claude.json agent-traces.db claude_desktop_config.json config.local.json main.jsonl managed-mcp.json
        managed-settings.json marketplace.json models_cache.json plugin.json product.json settings.local.json
        signals.json summary.json updates.jsonl state.db rollout-*.jsonl
        agent-*.jsonl title-*.jsonl state_*.sqlite _*.sqlite""",
    "shipped with the plugin, never written": "prices.json shipped_codex_hook_templates.json command-filters.json",
    "test and replay inputs": "abc123.jsonl fixture.jsonl fixture-ts.jsonl credentials.json selftest-session.jsonl",
}
_TABLE = re.compile(r"CREATE\s+(?:VIRTUAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"'`\[]?([A-Za-z_][A-Za-z0-9_]*)", re.I)
_FILE = re.compile(r"[\w.*-]*[\w*]\.(?:jsonl|json|lock|lease|qlease|db|sqlite3?|marker|stamp|pending|flag)")
_TS_STRING = re.compile(r"""(["'`])((?:(?!\1).)*)\1""")
_EDGE = re.compile(r"^\s*(\[\*\]|\w+)\s*-->\s*(\[\*\]|\w+)")
_STATE = re.compile(r"^\s*state\s+(?:\"[^\"\n]*\"\s+as\s+)?(\w+)", re.M)
_DEFECT = re.compile(r"\| *(?:\d+|\*{0,2}D\d+\*{0,2}) *\|")


def not_ours() -> set[str]:
    return {name for names in NOT_OURS.values() for name in names.split()}


def _py_strings(text: str) -> list[str]:
    """String values in code; docstrings are prose and do not count."""
    tree = ast.parse(text)
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    plain = [node.value for node in ast.walk(tree)
             if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose]
    computed = ["".join(part.value if isinstance(part, ast.Constant) else "*" for part in node.values)
                for node in ast.walk(tree) if isinstance(node, ast.JoinedStr)]
    return plain + [re.sub(r"\*+", "*", value) for value in computed]


def _fixed_parts(name: str) -> list[str]:
    return [part for part in name.split("*") if len(part) > 2]


def saved_names(root: Path) -> dict[str, set[str]]:
    """{table or file name: files that mention it}"""
    found: dict[str, set[str]] = {}
    sources = [(p, _py_strings) for folder in PYTHON for p in sorted((root / folder).rglob("*.py"))]
    sources += [(p, lambda text: [m.group(2) for m in _TS_STRING.finditer(text)] + [text[m.start():m.end()] for m in _TABLE.finditer(text)])
                for folder in TYPESCRIPT for p in sorted((root / folder).rglob("*.ts"))]
    for path, strings in sources:
        rel = path.relative_to(root)
        if {"node_modules", "dist", "tests", "test", "types", "__pycache__"} & set(rel.parts) or ".test." in path.name:
            continue
        for value in strings(path.read_text(encoding="utf-8")):
            names = set(_TABLE.findall(value)) - {"IF"}
            tail = value.replace("\\", "/").rsplit("/", 1)[-1]
            if _FILE.fullmatch(tail) and ("*" not in tail or len(_fixed_parts(tail)) > 1 or not tail.startswith("*")):
                names.add(tail)
            for name in names - not_ours():
                found.setdefault(name, set()).add(str(rel))
    return found


def mapped_names(maps: dict[str, str]) -> set[str]:
    """Every name inside backticks in any map."""
    out: set[str] = set()
    for text in maps.values():
        for span in re.findall(r"`([^`\n]+)`", text):
            out.update(re.findall(r"[\w.-]+", span))
    return out


def diagram_gaps(text: str) -> list[str]:
    gaps = []
    for number, block in enumerate(re.findall(r"```mermaid\s*\n\s*stateDiagram-v2(.*?)```", text, re.S), 1):
        edges = [m.groups() for m in map(_EDGE.match, block.splitlines()) if m]
        states = {s for edge in edges for s in edge} | set(_STATE.findall(block))
        states -= {"[*]"}
        reached, todo = set(), ["[*]"]
        while todo:
            here = todo.pop()
            for a, b in edges:
                if a == here and b != "[*]" and b not in reached:
                    reached.add(b)
                    todo.append(b)
        leaves = {a for a, b in edges if a != b}
        gaps += [f"diagram {number}: {s} cannot be reached" for s in sorted(states - reached)]
        gaps += [f"diagram {number}: {s} has no way out" for s in sorted(states - leaves)]
    return gaps


def check(root: Path = ROOT) -> list[str]:
    folder = root / MAPS
    maps = {p.name: p.read_text(encoding="utf-8") for p in sorted(folder.glob("*.md"))}
    readme, defects = maps.pop("README.md"), maps.pop("DEFECTS.md")
    problems = []
    known = mapped_names(maps)
    written = {word for text in maps.values() for span in re.findall(r"`([^`\n]+)`", text)
               for word in re.split(r"[/\s]", re.sub(r"<[^<>]*>|\{[^{}]*\}", "X", span))}
    for name, where in sorted(saved_names(root).items()):
        if "*" in name:
            shape = "*" + name if name[0] in "-_" else name  # the code added its own start
            mapped = any(fnmatch.fnmatchcase(word, shape) for word in written)
        else:
            mapped = name in known
        if not mapped:
            problems.append(f"unmapped: `{name}` ({', '.join(sorted(where)[:3])})")
    tests = {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in (root / "tests").glob("test_*.py")}
    for name, text in maps.items():
        for section in SECTIONS:
            if not re.search(rf"^## .*{re.escape(section)}" if section != "States" else r"^## .*States\b", text, re.M):
                problems.append(f"{name}: no '{section}' section")
        if "stateDiagram-v2" not in text:
            problems.append(f"{name}: no state diagram")
        problems += [f"{name}: {gap}" for gap in diagram_gaps(text)]
        if f"({name})" not in readme:
            problems.append(f"{name}: not in the README inventory")
    for name, text in {**maps, "DEFECTS.md": defects}.items():
        for file, test in re.findall(r"(tests/test_\w+\.py)(?:::(test_\w+))?", text):
            if file not in tests:
                problems.append(f"{name}: names {file}, which does not exist")
            elif test and f"def {test}(" not in tests[file]:
                problems.append(f"{name}: names {file}::{test}, which does not exist")
    problems += [f"DEFECTS.md: open defect: {line[:120]}" for line in defects.splitlines()
                 if _DEFECT.match(line) and "**FIXED**" not in line]
    return problems


def main(argv: list[str]) -> int:
    problems = check()
    if argv[:1] == ["--map"]:  # while writing one map: its own gaps only
        if not (ROOT / MAPS / argv[1]).is_file():
            problems = [f"{argv[1]}: no such map"]
        problems = [p for p in problems if p.startswith(argv[1]) and "README inventory" not in p]
    for problem in problems:
        print(problem)
    print(f"state maps: {'OK' if not problems else str(len(problems)) + ' gap(s)'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
