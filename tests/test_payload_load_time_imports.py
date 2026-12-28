"""Every shipped payload or required-file list holds what its files import at load time.

A new module that an existing one imports at the top must join each list that
names the importer, or the installed copy dies on import (or a doctor calls a
broken tree healthy). Lists are found by scanning the scripts, so a new list
cannot be forgotten either.
"""
import ast
import fnmatch
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
PREFIX = "skills/token-optimizer/scripts/"
PACKAGE = "_MEASURE_PACKAGE_FILES"
# Calls that load a file by its path instead of importing it by name.
BY_PATH = {"spec_from_file_location", "SourceFileLoader", "run_path"}

# list -> other lists of the same file that ship or are checked with it
LISTS = {
    ("antigravity_install", "_PAYLOAD_MODULES"): (),
    ("copilot_install", "_PAYLOAD_MODULES"): (),
    ("cursor_install", "_PAYLOAD_MODULES"): (),
    ("grok_install", "_PAYLOAD_MODULES"): (),
    ("devin_source", "PAYLOAD"): (),
    ("hermes_install", "_RUNTIME_MODULES"): (),
    ("hermes_install", "_ENGINE_SCRIPTS"): (PACKAGE,),
    ("hermes_doctor", "_COPIED_RUNTIME_MODULES"): (),
    ("hermes_doctor", "REQUIRED_PLUGIN_FILES"): (),
    ("hermes_doctor", "REQUIRED_ENGINE_SCRIPTS"): (PACKAGE,),
    ("hermes_doctor", "SKILL_INSTALL_FILES"): (PACKAGE,),
    ("codex_doctor", "REQUIRED_FILES"): (PACKAGE,),
    ("codex_doctor", "SKILL_INSTALL_FILES"): (PACKAGE,),
    ("cloud_kit", "_REQUIRED"): (),
}
# Package lists: they only count together with the lists above that name them.
NOT_PAYLOADS = {
    ("codex_doctor", PACKAGE), ("hermes_doctor", PACKAGE), ("hermes_install", PACKAGE),
}
# Imports with a working fallback: the copied file runs without them.
OPTIONAL = {
    ("copilot_install", "hermes_state.py"), ("grok_install", "hermes_state.py"),
    ("cursor_install", "hermes_state.py"),
    ("hermes_install", "hermes_doctor.py"), ("hermes_doctor", "hermes_doctor.py"),
    ("hermes_install", "utf8_io.py"), ("hermes_doctor", "utf8_io.py"),
}
COPIES = {"antigravity_install", "copilot_install", "cursor_install", "grok_install", "devin_source"}


def _strings(module, name):
    """The literal strings of a module-level constant (a plain tuple or one built from literals)."""
    for node in ast.parse((SCRIPTS / f"{module}.py").read_text(encoding="utf-8")).body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            found = [n.value for n in ast.walk(node.value)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            if any(isinstance(n, (ast.GeneratorExp, ast.ListComp)) for n in ast.walk(node.value)):
                pkg = PREFIX + "_measure/"
                found = [pkg + f if (SCRIPTS / "_measure" / f).is_file() and "/" not in f else f for f in found]
            return found
    raise AssertionError(f"{module}.{name} is gone; update LISTS")


def _script(name):
    """Path relative to scripts/, or None for anything that is not a file there."""
    for prefix in (PREFIX, "scripts/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name if name.endswith(".py") and (SCRIPTS / name).is_file() else None


def _targets(node, package):
    if isinstance(node, ast.Import):
        dotted = [alias.name for alias in node.names]
    else:
        base = ".".join(filter(None, [package if node.level else "", node.module or ""]))
        dotted = [base] + [f"{base}.{alias.name}" for alias in node.names]
    for name in dotted:
        path = name.replace(".", "/")
        if (SCRIPTS / f"{path}.py").is_file():
            yield f"{path}.py"
        elif (SCRIPTS / path / "__init__.py").is_file():
            yield f"{path}/__init__.py"
        if "/" in path and (SCRIPTS / path.split("/")[0] / "__init__.py").is_file():
            yield path.split("/")[0] + "/__init__.py"


def _load_time(rel, guarded=False):
    """Sibling modules `rel` imports when it loads. Guarded = inside a try that catches."""
    package = rel.split("/")[0] if "/" in rel else ""
    found = set()

    def by_path(node):
        """Files loaded by path in one statement, not inside a function it defines."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return
        if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in BY_PATH:
            names = [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            found.update(rel for rel in map(_script, names) if rel)
        for child in ast.iter_child_nodes(node):
            by_path(child)

    def walk(body, inside, caught=False):
        for node in body:
            if not isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While, ast.ClassDef)):
                # A by-path load in an except handler is the last resort: nothing catches it there.
                if not caught or guarded:
                    by_path(node)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if not inside or guarded:
                    found.update(_targets(node, package))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            elif isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
                walk(node.orelse, inside, caught)
            else:
                for field in ("body", "orelse", "finalbody"):
                    tried = field == "body" and bool(getattr(node, "handlers", None))
                    walk(getattr(node, field, None) or [], inside or tried, caught or tried)
                for handler in getattr(node, "handlers", None) or []:
                    walk(handler.body, True, caught)

    walk(ast.parse((SCRIPTS / rel).read_text(encoding="utf-8")).body, False)
    return found


def _missing(files, guarded=False):
    return {f"{rel} needs {need}" for rel in files for need in _load_time(rel, guarded) if need not in files}


def _files(module, name):
    names = _strings(module, name)
    for extra in LISTS[(module, name)]:
        names += _strings(module, extra)
    return {rel for rel in map(_script, names) if rel}


@pytest.mark.parametrize("module,name", sorted(LISTS))
def test_list_holds_every_load_time_import(module, name):
    files = _files(module, name)
    assert len(files) >= 3, "the walker found no list to check"
    missing = _missing(files)
    assert not missing, f"{module}.{name}: {sorted(missing)}"


@pytest.mark.parametrize("module,name", sorted(
    (m, n) for m, n in LISTS if m in COPIES or n in ("_RUNTIME_MODULES", "_COPIED_RUNTIME_MODULES")))
def test_copied_payload_names_every_optional_import_it_leaves_out(module, name):
    missing = {line.split(" needs ")[1] for line in _missing(_files(module, name), guarded=True)}
    assert {m for m in missing if (module, m) not in OPTIONAL} == set()


def test_bash_compress_never_ships_without_the_credential_patterns():
    """It loads them on first use, so no load-time check can miss them (#148)."""
    lists = {key: _files(*key) for key in LISTS if key[0] in COPIES}
    shipping = {key: files for key, files in lists.items() if "bash_compress.py" in files}
    assert ("cursor_install", "_PAYLOAD_MODULES") in shipping
    for key, files in shipping.items():
        assert {"credential_patterns.py", "credential_url_patterns.py"} <= files, key


def test_no_list_of_scripts_escapes_the_walk():
    found = set()
    for path in sorted(SCRIPTS.glob("*.py")):
        if not any(fnmatch.fnmatch(path.stem, p) for p in ("*_install", "*_doctor", "*_kit", "*_source", "install_*")):
            continue
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
                continue
            if sum(1 for n in ast.walk(node.value) if isinstance(n, ast.Constant)
                   and isinstance(n.value, str) and _script(n.value)) < 3:
                continue
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                found.add((path.stem, target.id))
    assert found - set(LISTS) - NOT_PAYLOADS == set()
    assert set(LISTS) <= found


def test_walker_sees_a_missing_module():
    """The instrument: drop one module from a real list and it must be named."""
    files = _files("cursor_install", "_PAYLOAD_MODULES")
    assert "session_store.py needs path_privacy.py" in _missing(files - {"path_privacy.py"})


def test_walker_sees_a_file_loaded_by_path_in_a_fallback():
    """hook_provenance falls back to loading its templates by path when the import fails."""
    files = _files("cursor_install", "_PAYLOAD_MODULES")
    assert "hook_provenance.py needs shipped_hook_templates.py" in _missing(files - {"shipped_hook_templates.py"})
