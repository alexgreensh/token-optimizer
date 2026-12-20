"""Race the detached writer against uninstall and pre-lease routing writers."""
import os
import re

import pytest

from test_routing_default import _load
from test_routing_mutation_guards import routing


def test_routing_worker_rejects_retargeted_home(tmp_path, monkeypatch):
    mod, rd, _, home = _load(tmp_path, monkeypatch)
    import routing_worker
    alias = home / "alias"
    first, second = home / ".claude", home / ".codex"
    alias.symlink_to(first, target_is_directory=True)
    monkeypatch.setattr(mod, "CLAUDE_DIR", alias)
    spawned = []
    monkeypatch.setattr(mod, "spawn_detached", lambda argv, **kw: spawned.append(argv) or object())
    rd.session_start(defer=True)
    alias.unlink()
    alias.symlink_to(second, target_is_directory=True)
    routing_worker.run(mod, *spawned[0][2:])
    assert not (second / "CLAUDE.md").exists()
    assert not rd.routing_injected_at(mod)


@pytest.mark.parametrize("existing", [False, True])
def test_routing_uninstall_cannot_claim_success_during_commit(tmp_path, monkeypatch, existing):
    mod, rd, _, home = _load(tmp_path, monkeypatch)
    import injection
    target = rd.global_instruction_file(mod)
    monkeypatch.setattr(rd, "managed_instruction_candidates", lambda f: [target])
    if existing:
        injection.inject_managed_block(target, rd.SECTION, "old", writer_version="1.0.0")
    write = injection._write_atomic
    busy = []

    def interleave(*args, **kwargs):
        try:
            rd.uninstall_routing(mod)
        except BlockingIOError:
            busy.append(True)
        write(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(injection, "_write_atomic", interleave)
        rd._inject_once(mod, [])
    assert busy and not rd.routing_removed_at(mod)
    assert "Model & Effort Routing" in target.read_text()
    assert rd.uninstall_routing(mod)["files"] == [str(target)]
    assert rd.routing_removed_at(mod) and "Model & Effort Routing" not in target.read_text()


OPEN = "<!-- TOKEN_OPTIMIZER:MODEL_ROUTING -->"
CLOSE = "<!-- /TOKEN_OPTIMIZER:MODEL_ROUTING -->"
PAIR = re.compile(re.escape(OPEN) + r".*?" + re.escape(CLOSE), re.DOTALL)


def _historical_payload(text):
    # d135c79e replaces only its first pair, and commits with unconditional rename.
    block = f"{OPEN}\nobsolete\n<!-- updated 2000-01-01T00:00 -->\n{CLOSE}"
    match = PAIR.search(text)
    if match:
        return text[:match.start()] + block + text[match.end():]
    return text.rstrip("\n") + "\n\n" + block + "\n"


def test_routing_recovers_newer_policy_after_stale_legacy_rename(routing):
    path, write = routing
    path.write_text("notes\n")
    temp = path.with_suffix(".historical.tmp")
    temp.write_text(_historical_payload(path.read_text()))
    write("5.14.0", "newest")
    os.replace(temp, path)
    # Even a lower current writer must recover the durable winner.
    write("5.13.99", "older")
    assert "newest" in path.read_text() and "v5.14.0" in path.read_text()
    assert path.read_text().startswith("notes\n") and "obsolete" not in path.read_text()


def test_routing_repairs_legacy_commit_before_readback(routing, monkeypatch):
    path, write = routing
    path.write_text("notes\n")
    temp = path.with_suffix(".historical.tmp")
    temp.write_text(_historical_payload(path.read_text()))
    replace = os.replace

    def interleave(source, destination):
        replace(source, destination)
        if destination == path and temp.exists():
            replace(temp, path)

    monkeypatch.setattr(os, "replace", interleave)
    write("5.14.0", "newest")
    assert "newest" in path.read_text() and "obsolete" not in path.read_text()
    assert path.read_text().startswith("notes\n")


def test_routing_uninstall_survives_delayed_automatic_marker(tmp_path, monkeypatch):
    mod, rd, _, _ = _load(tmp_path, monkeypatch)
    target = rd.global_instruction_file(mod)
    monkeypatch.setattr(rd, "managed_instruction_candidates", lambda f: [target])
    record = rd.record_injection

    def interleave(*args, **kwargs):
        rd.uninstall_routing(mod)
        record(*args, **kwargs)

    monkeypatch.setattr(rd, "record_injection", interleave)
    rd._inject_once(mod, [])
    assert rd.routing_removed_at(mod)
    assert "Model & Effort Routing" not in target.read_text()
    rd.session_start(mod, defer=True)
    assert not rd.routing_injected_at(mod)


def test_routing_upgrades_unwrapped_version_even_if_advice_matches(routing):
    path, write = routing
    path.write_text(f"{OPEN}\nnewest\n<!-- updated 2026-12-20T00:00 v5.13.9 -->\n{CLOSE}\n")
    write("5.14.0", "newest")
    path.write_text(_historical_payload(path.read_text()))
    assert "newest" in path.read_text() and "v5.14.0" in path.read_text()


@pytest.mark.parametrize("uninstall", [True, False])
def test_routing_legacy_remove_reinsert_is_manageable(routing, uninstall):
    import injection
    path, write = routing
    write("5.14.0", "newest")
    text = PAIR.sub("", path.read_text()) + "user notes\n"
    path.write_text(_historical_payload(text))
    if uninstall:
        injection.remove_managed_block(path, "MODEL_ROUTING")
    else:
        write("5.14.0", "newest")
    saved = path.read_text()
    assert "user notes" in saved and "obsolete" not in saved
    assert ("newest" in saved) is not uninstall
