"""Every file the Hermes Desktop bar needs is in every list that ships or checks it.

Two lanes shipped a missing file: a new module was imported by an installer but
left out of a closed-set or mirror list. These tests walk the lists from the
files on disk, so a new file that is not listed fails here.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "token-optimizer" / "scripts"
MIRRORS = (ROOT / "plugins" / "token-optimizer" / "skills" / "token-optimizer" / "scripts",
           ROOT / "cowork" / "token-optimizer" / "skills" / "token-optimizer" / "scripts")
BAR_SRC = ROOT / "hermes" / "desktop" / "token-optimizer-bar"
BAR_RUNTIME_SCRIPTS = ("hermes_install.py", "hermes_doctor.py", "hermes_desktop_bar.py")

sys.path.insert(0, str(SCRIPTS))


def _repo_imports(script: Path) -> set[str]:
    local = {p.stem for p in SCRIPTS.glob("*.py")}
    names: set[str] = set()
    for node in ast.walk(ast.parse(script.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names & local


def _closure() -> set[str]:
    """Repo modules the Hermes installer and doctor load, transitively."""
    todo, seen = [Path(name).stem for name in BAR_RUNTIME_SCRIPTS], set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo.extend(_repo_imports(SCRIPTS / f"{name}.py") - seen)
    return seen


def test_bar_package_ships_every_file_in_its_folder():
    import hermes_desktop_bar
    on_disk = sorted(str(p.relative_to(BAR_SRC)).replace("\\", "/") for p in BAR_SRC.rglob("*")
                     if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    assert sorted(hermes_desktop_bar.BAR_FILES) == on_disk


def test_doctor_checks_the_same_file_list_the_installer_copies():
    import hermes_desktop_bar
    source = (SCRIPTS / "hermes_doctor.py").read_text(encoding="utf-8")
    assert "bar_status(" in source and "from hermes_desktop_bar import" in source
    # bar_status walks BAR_FILES, the list install_bar copies: one list, not two.
    for fn in (hermes_desktop_bar.install_bar, hermes_desktop_bar.bar_status):
        assert "BAR_FILES" in fn.__code__.co_names


def test_every_module_the_installer_and_doctor_load_is_in_the_devin_closed_set():
    import devin_source
    missing = sorted(_closure() - devin_source.REPO_MODULES)
    assert not missing, f"repo modules outside devin_source.REPO_MODULES: {missing}"
    assert "hermes_desktop_bar" in _closure()


def test_every_module_the_installer_and_doctor_load_is_in_both_mirrors_unchanged():
    for name in sorted(_closure()):
        canonical = (SCRIPTS / f"{name}.py").read_bytes()
        for mirror in MIRRORS:
            copy = mirror / f"{name}.py"
            assert copy.is_file(), f"{copy} missing"
            assert copy.read_bytes() == canonical, f"{copy} differs from {SCRIPTS / name}.py"


def test_main_payload_never_ships_the_bar_but_the_bar_is_in_the_hermes_sparse_paths():
    install_sh = (ROOT / "install.sh").read_text(encoding="utf-8")
    # install.sh --hermes materializes skills/ and hermes/; the bar lives under hermes/.
    assert '_materialize_from_pin "$script_dir" "$measure_py" skills/ hermes/' in install_sh
    assert BAR_SRC.is_relative_to(ROOT / "hermes")
    installer = (SCRIPTS / "hermes_install.py").read_text(encoding="utf-8")
    assert 'f.relative_to(payload).parts[0] != "desktop"' in installer


def test_ci_runs_the_bar_tests():
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert "unittest discover -s hermes/desktop/tests" in workflow
    assert "node hermes/desktop/tests/renderer-integration.cjs" in workflow


def test_the_bar_adds_no_dependency():
    """Stdlib only, plus what Hermes itself provides in its own process (FastAPI, its modules)."""
    hermes_provided = {"fastapi", "hermes_constants", "hermes_cli"}
    for script in [BAR_SRC / "__init__.py", BAR_SRC / "dashboard" / "plugin_api.py", SCRIPTS / "hermes_desktop_bar.py"]:
        tree = ast.parse(script.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names.add(node.module.split(".")[0])
        extra = names - set(sys.stdlib_module_names) - hermes_provided - {"__future__"}
        assert not extra, f"{script.name} imports {sorted(extra)}"
    plugin_js = (BAR_SRC / "desktop" / "plugin.js").read_text(encoding="utf-8")
    imports = sorted(set(__import__("re").findall(r"^import .* from '([^']+)'", plugin_js, flags=__import__("re").M)))
    assert imports == ["@hermes/plugin-sdk", "react", "react/jsx-runtime"], imports
    for manifest in ("package.json", "vscode-extension/package.json"):
        text = (ROOT / manifest).read_text(encoding="utf-8")
        assert "fastapi" not in text.lower() and '"react"' not in text, manifest
