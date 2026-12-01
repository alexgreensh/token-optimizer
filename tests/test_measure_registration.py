"""Every _measure module is in every list that ships, warms or checks it.

A module missing from one list works in the checkout and is absent from one
install, so nothing fails until a user runs it. The modules come from disk.
"""
import ast
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = "skills/token-optimizer/scripts/"
MANIFEST = "scripts/measure_split_manifest.json"
CHECKER = "scripts/check_measure_split.py"
# (file, the sequence of file names in it)
LISTS = (
    ("hooks/module_runner.py", "_MEASURE_PACKAGE_SOURCES"),
    ("scripts/check_measure_split_payload.py", "SOURCES"),
    (SCRIPTS + "_measure/__init__.py", "RUNTIME_SOURCES"),
    (SCRIPTS + "cloud_kit.py", "_measure/"),
    (SCRIPTS + "codex_doctor.py", "_MEASURE_PACKAGE_FILES"),
    (SCRIPTS + "hermes_doctor.py", "_MEASURE_PACKAGE_FILES"),
    (SCRIPTS + "hermes_install.py", "_MEASURE_PACKAGE_FILES"),
)
DOMAINS = ("runtime", "pricing", "audit", "dashboard", "lifecycle", "sessions", "trends", "cache_policy",
           "daemon", "quality_archive", "continuity", "savings", "cli")


def on_disk():
    return {path.stem for path in (REPO / SCRIPTS / "_measure").glob("*.py")}


def texts():
    files = {name for name, _ in LISTS} | {MANIFEST, CHECKER}
    return {name: (REPO / name).read_text(encoding="utf-8") for name in files}


def _strings(node):
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _assigned(source, name):
    """Strings in every assignment to one module-level name, "+=" included."""
    found = set()
    for node in ast.parse(source).body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            found |= _strings(node)
    return found


def _cloud(source):
    """The tuple a generator prefixes with the _measure folder."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, (ast.GeneratorExp, ast.ListComp)) and isinstance(node.elt, ast.BinOp)
                and SCRIPTS + "_measure/" in _strings(node.elt)):
            found |= _strings(node.generators[0].iter)
    return found


def listed(source, name):
    strings = _cloud(source) if name == "_measure/" else _assigned(source, name)
    if name in ("SOURCES", "RUNTIME_SOURCES"):  # these two add the domains by name
        strings |= {domain + ".py" for domain in DOMAINS}
    return {value.rsplit("/", 1)[-1][:-3] for value in strings if value.endswith(".py")}


def problems(sources):
    modules, out = on_disk(), []
    for file, name in LISTS:
        out += [f"{module} is missing from {name} in {file}" for module in sorted(modules - listed(sources[file], name))]
    # A helper is owned by the checker's HELPER_NAMES (the older ones) or by the
    # manifest's helper_modules (where new ones go).
    owned = _assigned(sources[CHECKER], "HELPER_NAMES") | set(json.loads(sources[MANIFEST])["helper_modules"])
    out += [f"{module} is missing from helper_modules in {MANIFEST}"
            for module in sorted(modules - owned - set(DOMAINS) - {"__init__", "_compat"})]
    return out


def test_every_module_on_disk_is_in_every_list():
    assert problems(texts()) == []


def test_new_helpers_go_in_the_manifest_not_the_checker():
    # The checker's list held 88 names with run_memo and connector_cache in it;
    # 88 - 2 = 86 older ones stay there. It only shrinks.
    names = _assigned(texts()[CHECKER], "HELPER_NAMES")
    assert len(names & on_disk()) <= 86
    assert not names & {"run_memo", "connector_cache"}


@pytest.mark.parametrize("module", ["run_memo", "connector_cache", "counted_closes", "cold_guard"])
@pytest.mark.parametrize("file,name", LISTS + ((MANIFEST, "helper_modules"),))
def test_a_module_removed_from_one_list_is_named_with_that_list(file, name, module):
    sources = texts()
    if file == MANIFEST:
        data = json.loads(sources[file])
        data["helper_modules"].remove(module)
        sources[file] = json.dumps(data)
    else:
        entry = ("_measure/" if name == "_MEASURE_PACKAGE_FILES" else "") + module + ".py"
        changed = sources[file].replace(f"'{entry}'", "'gone.txt'").replace(f'"{entry}"', '"gone.txt"')
        assert changed != sources[file]
        sources[file] = changed
    assert problems(sources) == [f"{module} is missing from {name} in {file}"]


def test_a_module_removed_from_the_checker_is_named():
    sources = texts()
    sources[CHECKER] = sources[CHECKER].replace("'transcript_stream'", "'gone'")
    assert problems(sources) == [f"transcript_stream is missing from helper_modules in {MANIFEST}"]
