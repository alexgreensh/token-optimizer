"""Regression tests for the PR #366 review findings and the follow-ups found
while merging it (workspace matching, invocationNum 0, doc claims)."""
from __future__ import annotations

import importlib
import json
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "token-optimizer" / "scripts"

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX path forms")


@pytest.fixture()
def ab(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    mod = importlib.import_module("antigravity_hook_bridge")
    runtime_env = importlib.import_module("runtime_env")
    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: tmp_path)
    monkeypatch.setattr(mod, "_to_dir", lambda home: tmp_path / "token-optimizer")
    return mod


def _setup(tmp_path, workdir, *, session_start_installed=False) -> None:
    d = tmp_path / "token-optimizer"
    d.mkdir(parents=True, exist_ok=True)
    cfg = {"antigravity_consent": True}
    if session_start_installed:
        cfg["antigravity_session_start_hook_installed"] = True
    (d / "config.json").write_text(json.dumps(cfg))
    (d / "restore-context.md").write_text(
        f"handoff\n- Working dir: {workdir}\n"
        "- NOTE: that session ended without a clean shutdown (crash/kill).\n"
    )


def _matches(ab, workdir, payload) -> bool:
    return ab._restore_matches_workspace(f"x\n- Working dir: {workdir}", payload)


# --- file:// URIs (finding: unquote) ---------------------------------------


@posix_only
def test_file_uri_forms_normalize_to_the_local_path(ab):
    local = ab._norm_workspace_path("/srv/w/My Project")
    for uri in (
        "file:///srv/w/My%20Project",
        "file://localhost/srv/w/My%20Project",
        "FILE:///srv/w/My%20Project",
        "file:/srv/w/My%20Project",
    ):
        assert ab._norm_workspace_path(uri) == local, uri


def test_remote_host_file_uri_and_relative_paths_fail_closed(ab):
    assert ab._norm_workspace_path("file://evil.example/srv/w") is None
    assert ab._norm_workspace_path("proj") is None
    assert ab._norm_workspace_path("./proj") is None
    assert ab._norm_workspace_path("") is None


# --- $HOME// paths (Neon) ----------------------------------------------------


@posix_only
@pytest.mark.parametrize(
    "restore_wd",
    ["$HOME//proj", "${HOME}//proj", "~//proj", "~/proj", "{home}//proj", "file://{home}//proj"],
)
def test_home_double_slash_paths_match_the_real_workspace(ab, monkeypatch, tmp_path, restore_wd):
    home = tmp_path / "h"
    (home / "proj").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    wd = restore_wd.replace("{home}", str(home))
    assert _matches(ab, wd, {"cwd": str(home / "proj")})
    assert _matches(ab, str(home / "proj"), {"workspacePaths": [wd]})


# --- ancestor matching must not leak across projects ------------------------


@posix_only
def test_cwd_at_home_or_root_does_not_receive_a_project_restore(ab, monkeypatch, tmp_path):
    home = tmp_path / "h"
    (home / "proj").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    assert not _matches(ab, home / "proj", {"cwd": str(home)})
    assert not _matches(ab, home / "proj", {"cwd": "/"})


@posix_only
def test_restore_recorded_at_home_or_root_matches_only_exactly(ab, monkeypatch, tmp_path):
    home = tmp_path / "h"
    (home / "proj").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    assert not _matches(ab, home, {"cwd": str(home / "proj")})
    assert not _matches(ab, "/", {"cwd": str(home / "proj")})
    assert _matches(ab, home, {"cwd": str(home)})


def test_subfolder_of_restored_project_still_matches(ab, tmp_path):
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    assert _matches(ab, proj, {"cwd": str(proj / "src")})
    assert not _matches(ab, tmp_path / "other", {"cwd": str(proj)})


# --- PreInvocation fallback + invocationNum 0 (finding + Neon) --------------

CID = "0f0e-11aa"
# to86-p366c: only an incomplete previous session injects, and only this fixed
# sentence; the file's own lines never pass through.
_FIXED_RESTORE = (
    "[Token Optimizer] The previous session in this folder ended without a "
    "clean shutdown; its work may be unfinished."
)


def _restored(out) -> bool:
    return bool(out.get("injectSteps"))


@pytest.mark.parametrize("num", [0, "0", 1, "1"])
def test_fallback_restores_on_first_invocation_including_zero(ab, tmp_path, num):
    proj = tmp_path / "proj"
    _setup(tmp_path, proj)
    out = ab.handle_pre_invocation({"invocationNum": num, "conversationId": CID, "cwd": str(proj)})
    assert out == {"injectSteps": [{"systemMessage": {"systemMessage": _FIXED_RESTORE}}]}


def test_fallback_injects_once_per_conversation(ab, tmp_path):
    proj = tmp_path / "proj"
    _setup(tmp_path, proj)
    base = {"conversationId": CID, "cwd": str(proj)}
    assert _restored(ab.handle_pre_invocation({**base, "invocationNum": 0}))
    assert ab.handle_pre_invocation({**base, "invocationNum": 1}) == {}


def test_fallback_without_conversation_id_restores_on_zero_or_one(ab, tmp_path):
    proj = tmp_path / "proj"
    _setup(tmp_path, proj)
    assert _restored(ab.handle_pre_invocation({"invocationNum": 0, "cwd": str(proj)}))
    assert _restored(ab.handle_pre_invocation({"invocationNum": 1, "cwd": str(proj)}))
    assert not _restored(ab.handle_pre_invocation({"invocationNum": 2, "cwd": str(proj)}))


@pytest.mark.parametrize("num", [None, True, False, 2, "x", -1, 1.0])
def test_fallback_ignores_other_invocation_values(ab, tmp_path, num):
    proj = tmp_path / "proj"
    _setup(tmp_path, proj)
    out = ab.handle_pre_invocation({"invocationNum": num, "conversationId": CID, "cwd": str(proj)})
    assert not _restored(out)


def test_fallback_off_once_session_start_hook_is_installed(ab, tmp_path):
    proj = tmp_path / "proj"
    _setup(tmp_path, proj, session_start_installed=True)
    for num in (0, 1):
        assert ab.handle_pre_invocation(
            {"invocationNum": num, "conversationId": CID, "cwd": str(proj)}
        ) == {}


def test_fallback_still_fails_closed_on_workspace_mismatch(ab, tmp_path):
    _setup(tmp_path, tmp_path / "proj")
    out = ab.handle_pre_invocation(
        {"invocationNum": 0, "conversationId": CID, "cwd": str(tmp_path / "other")}
    )
    assert not _restored(out)


# --- docs carry no unsupported benchmark claims (finding: log in docs) ------

_DOCS = [
    ROOT / "docs" / "antigravity.md",
    ROOT / "antigravity" / "README.md",
    ROOT / "HOOKS.md",
    ROOT / "docs-site" / "src" / "content" / "docs" / "platforms" / "antigravity.mdx",
    ROOT / "docs-site" / "src" / "content" / "docs" / "install" / "antigravity.mdx",
]
_UNSUPPORTED = re.compile(
    r"ABBA|Latin square|5-rep|Synthetic A/B|%TEMP%|results below|"
    r"-39\.9%|58\.8%|16\.6%|48\.8%|PreInvocation #1",
    re.IGNORECASE,
)


@pytest.mark.parametrize("doc", _DOCS, ids=lambda p: p.name)
def test_antigravity_docs_have_no_unsupported_benchmark_claims(doc):
    hits = _UNSUPPORTED.findall(doc.read_text(encoding="utf-8"))
    assert hits == [], f"{doc}: {hits}"
