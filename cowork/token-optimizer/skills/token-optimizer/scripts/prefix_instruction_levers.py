"""Zero-loss apply-safe levers for instruction deduplication and skill-listing trims.

Extends Token Optimizer's existing apply-safe preview/token/lock/backup/receipt/undo
flow with two zero-quality-loss prefix-shrinking actions:
  1. `dedupe_instructions:<slug>`: removes exact-duplicate paragraphs from a lower-
     precedence instruction file when an identical copy is already loaded in a
     higher-precedence canonical file. When the file is shared through git and the
     other copy is not, the offer says who loses the rule and is not preselected.
  2. `trim_skill_listing:<name>`: adds `disable-model-invocation: true` to a
     never-used, listed SKILL.md frontmatter so it drops out of the always-loaded
     skill listing while remaining manually callable via `/<name>`.

Explicit state machine per mutated file:
  CLEAN -> PREVIEWED (read-only token) -> BACKUP_WRITTEN (lock + fsync backup
  + pending/intent receipt) -> APPLIED (atomic temp+fsync+replace+dir-fsync +
  readback verify + applied/complete receipt) -> UNDONE (fail-closed check
  against after_sha256, atomic restore to before_sha256).

Lives outside `_measure/` mandatory hook sources (0 ms hot-path latency added).
Compatible with Python 3.9 (stdlib only).
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

import instruction_audit as ia


def _file_identity(path: Path) -> list[int]:
    info = path.lstat()
    return [info.st_dev, info.st_ino, info.st_mode]


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_backup(backup_dir: Path, filename: str, raw_bytes: bytes) -> Path:
    if backup_dir.is_symlink() or not backup_dir.is_dir():
        raise ValueError("invalid backup directory")
    dest = backup_dir / filename
    if dest.exists() or dest.is_symlink():
        raise ValueError("backup file already exists")
    fd, tmp = tempfile.mkstemp(prefix=".bak-", dir=str(backup_dir))
    try:
        with os.fdopen(fd, "wb") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            out.write(raw_bytes)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dest)
        _fsync_dir(backup_dir)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    if dest.is_symlink() or ia.sha256_bytes(dest.read_bytes()) != ia.sha256_bytes(raw_bytes):
        raise OSError("backup verification failed")
    return dest


def _atomic_write_verified(
    path: Path,
    new_bytes: bytes,
    expected_sha256: str,
    expected_identity: list[int] | None = None,
    *,
    on_replaced=None,
) -> bool:
    if not ia.is_regular_non_symlink(path):
        return False
    cur_id = _file_identity(path)
    if expected_identity is not None and cur_id != expected_identity:
        return False
    if ia.sha256_bytes(path.read_bytes()) != expected_sha256:
        return False
    mode = cur_id[2] & 0o777
    fd, tmp = tempfile.mkstemp(prefix=".to-apply-", dir=str(path.parent))
    replaced = False
    try:
        with os.fdopen(fd, "wb") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), mode)
            out.write(new_bytes)
            out.flush()
            os.fsync(out.fileno())
        if (
            not ia.is_regular_non_symlink(path)
            or _file_identity(path) != cur_id
            or ia.sha256_bytes(path.read_bytes()) != expected_sha256
        ):
            return False
        os.replace(tmp, path)
        replaced = True
        _fsync_dir(path.parent)
        if callable(on_replaced):
            on_replaced()
        return ia.is_regular_non_symlink(path) and ia.sha256_bytes(path.read_bytes()) == ia.sha256_bytes(new_bytes)
    finally:
        if not replaced and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _slug_for_path(path_str: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(path_str).name).strip("_") or "file"
    return f"{base}_{ia.sha256_text(path_str)[:8]}"


def _old_enough(path: Path, days: int = 30) -> bool:
    from _measure import instruction_reach  # noqa: PLC0415
    try:
        return instruction_reach.changed_at(path.lstat()) <= (datetime.now() - timedelta(days=days)).timestamp()
    except OSError:
        return False


def _git_share(path: Path) -> tuple[str, str] | None:
    """(repository, "tracked" or "new") when others get this file through git, else None.

    A repository git cannot answer for counts as shared: better one warning too many.
    """
    folder = Path(os.path.realpath(path.parent))
    repo = next((d for d in (folder, *folder.parents) if (d / ".git").exists()), None)
    if repo is None:
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for state, flags in (("tracked", ["--cached"]), ("new", ["--others", "--exclude-standard"])):
        try:
            out = subprocess.run(
                ["git", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-C", str(folder), "ls-files", *flags, "--", path.name],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return "", "tracked"
        if out.returncode != 0:
            return "", "tracked"
        if out.stdout.strip():
            return str(repo), state
    return None


def _pick_copies(path: Path, holders: dict[str, list[tuple[str, str]]]) -> tuple[dict[str, tuple[str, str]], bool, bool]:
    """({paragraph: the copy that stays}, is the file shared, do others lose the paragraphs).

    In a shared file, paragraphs whose other copy travels with the same repository are
    offered alone; the rest are offered only when there are none of those.
    """
    first = {ph: found[0] for ph, found in holders.items()}
    share = _git_share(path)
    if share is None:
        return first, False, False
    shares: dict[str, tuple[str, str] | None] = {}
    kept: dict[str, tuple[str, str]] = {}
    for ph, found in holders.items():
        for copy in found:
            if copy[0] not in shares:
                shares[copy[0]] = _git_share(Path(copy[0]))
            other = shares[copy[0]]
            if other and other[0] and other[0] == share[0] and (other[1] == "tracked" or share[1] == "new"):
                kept[ph] = copy
                break
    return (kept, True, False) if kept else (first, True, True)


def plan_dedupe_items(
    facade,
    scope: dict[str, Any],
    activity: dict[str, Any],
    targets,
    prefix_cost,
    *,
    cwd: Path | None = None,
) -> list[dict[str, Any]]:
    """Build guarded apply-safe items for exact-duplicate removal across instruction layers."""
    if int(activity.get("total_requests") or 0) <= 0:
        return []
    layer_files, _ = ia.collect_instruction_layers(facade, cwd=cwd)
    _, per_file_dups = ia.find_cross_layer_duplicates(layer_files, facade=facade)

    items: list[dict[str, Any]] = []
    for entry in layer_files:
        if not entry["mutable"]:
            continue
        fpath = Path(entry["path"])
        pf = per_file_dups.get(entry["path"])
        if not pf or not pf["hashes"]:
            continue
        copies, shared, others_lose = _pick_copies(fpath, pf["holders"])
        canonical_pairs: list[list[str]] = []
        canonical_ok = True
        for cpath_str, csha in sorted(set(copies.values())):
            if not ia.is_regular_non_symlink(Path(cpath_str)):
                canonical_ok = False
                break
            canonical_pairs.append([cpath_str, csha])
        if not canonical_ok or not canonical_pairs:
            continue

        new_text, removed_cnt = ia.remove_duplicate_paragraphs(entry["text"], set(copies), facade=facade)
        if removed_cnt <= 0 or new_text == entry["text"]:
            continue
        saved_tok = max(
            0,
            ia.estimate_tokens_text(facade, entry["text"]) - ia.estimate_tokens_text(facade, new_text),
        )
        if saved_tok <= 0:
            continue

        ups = prefix_cost.expected_units_per_session(facade, activity, saved_tok)
        home_str = str(getattr(facade, "HOME", ""))
        display = entry["path"].replace(home_str, "~") if home_str else entry["path"]
        label = f"Remove {removed_cnt} exact-duplicate paragraph(s) from {display}"
        if others_lose:
            where = ", ".join(c[0].replace(home_str, "~") if home_str else c[0] for c in canonical_pairs)
            label += " (shared through git: other people lose them)"
            basis = (
                f"This file is shared through git, and the only other copy is not in that repository ({where}). "
                "Once you commit this, teammates, CI and cloud sessions no longer get these rules. "
                f"Your own sessions still do, and save ~{saved_tok} tokens/request"
            )
        else:
            basis = (
                f"{removed_cnt} exact-duplicate paragraph{'s' if removed_cnt != 1 else ''} already loaded in "
                f"higher-precedence instruction layer(s); saves ~{saved_tok} tokens/request (zero loss)"
            )
            if shared:
                basis += "; this file is shared through git, and the copy that stays is in the same repository"
        if ups is not None:
            basis += f", ~{ups:.1f} units/session"

        items.append({
            "id": "dedupe_instructions:" + _slug_for_path(entry["path"]),
            "kind": "dedupe_instructions",
            "label": label,
            "tokens_per_request": saved_tok,
            "expected_units_per_session": ups,
            "net_usd_month": None,
            "own_cost_usd_month": 0.0,
            "target_scope": dict(
                scope,
                path=entry["path"],
                sha256=entry["sha256"],
                identity=_file_identity(fpath),
                canonical_files=canonical_pairs,
                paragraph_hashes=sorted(copies),
                shared_through_git=shared,
            ),
            "basis": basis,
            "undo": "measure.py apply-safe --undo <receipt_id>",
            "default_selected": not others_lose,
        })
    return items


def apply_dedupe_instructions(
    facade,
    item: dict[str, Any],
    backup_dir: Path,
    targets,
    *,
    on_before_replace=None,
    on_replaced=None,
) -> dict[str, Any]:
    """Apply one approved exact-duplicate removal with backup, canonical check, and atomic write."""
    target = item.get("target_scope") or {}
    scope = targets.context(facade)
    if any(k in target and target[k] != v for k, v in scope.items()):
        return {"ok": False}
    raw_path = target.get("path")
    expected_sha = target.get("sha256")
    expected_id = target.get("identity")
    canon_files = target.get("canonical_files") or []
    para_hashes = set(target.get("paragraph_hashes") or ())
    if not raw_path or not expected_sha or not canon_files or not para_hashes:
        return {"ok": False}

    fpath = Path(raw_path)
    if not ia.is_regular_non_symlink(fpath) or _file_identity(fpath) != expected_id:
        return {"ok": False}
    loaded = ia.read_text_and_bytes(fpath)
    if loaded is None or ia.sha256_bytes(loaded[0]) != expected_sha:
        return {"ok": False}
    before_bytes, before_text = loaded

    # Zero-loss invariant: EVERY canonical file must still match sha256 AND hold every hash.
    canon_hashes_present: set[str] = set()
    for cpath_str, csha in canon_files:
        cpath = Path(cpath_str)
        if not ia.is_regular_non_symlink(cpath):
            return {"ok": False}
        cloaded = ia.read_text_and_bytes(cpath)
        if cloaded is None or ia.sha256_bytes(cloaded[0]) != csha:
            return {"ok": False}
        for blk in ia.split_markdown_blocks(cloaded[1], facade=facade):
            if not blk["blank"] and not blk["protected"]:
                canon_hashes_present.add(blk["hash"])
    if not para_hashes.issubset(canon_hashes_present):
        return {"ok": False}

    after_text, removed_cnt = ia.remove_duplicate_paragraphs(before_text, para_hashes, facade=facade)
    if removed_cnt <= 0 or after_text == before_text:
        return {"ok": False}
    after_bytes = after_text.encode("utf-8")
    after_sha = ia.sha256_bytes(after_bytes)

    bak_path = _write_backup(backup_dir, f"instr-{_slug_for_path(raw_path)}.bak", before_bytes)
    if callable(on_before_replace):
        on_before_replace(str(bak_path), expected_sha, after_sha)
    ok = _atomic_write_verified(
        fpath, after_bytes, expected_sha, expected_id,
        on_replaced=lambda: on_replaced(str(bak_path), expected_sha, after_sha) if callable(on_replaced) else None,
    )
    return {
        "ok": ok,
        "backup_file": str(bak_path),
        "before_sha256": expected_sha,
        "after_sha256": after_sha,
        "removed_paragraphs": removed_cnt,
    }


def _undo_backed_up_file(facade, item: dict[str, Any]) -> bool:
    """Fail-closed atomic restore for instruction dedupe or skill frontmatter edits."""
    target_path_str = (item.get("target_scope") or {}).get("path")
    bak_str = item.get("backup_file")
    before_sha = item.get("before_sha256")
    after_sha = item.get("after_sha256")
    if not target_path_str or not bak_str or not before_sha or not after_sha:
        return False

    backup_root = (facade.SNAPSHOT_DIR / "apply-safe-backups").resolve()
    bak_path = Path(bak_str)
    try:
        bak_path.resolve().relative_to(backup_root)
    except (OSError, ValueError):
        return False
    if not ia.is_regular_non_symlink(bak_path):
        return False
    orig_bytes = bak_path.read_bytes()
    if ia.sha256_bytes(orig_bytes) != before_sha:
        return False

    fpath = Path(target_path_str)
    if not ia.is_regular_non_symlink(fpath):
        return False
    cur_sha = ia.sha256_bytes(fpath.read_bytes())
    if cur_sha == before_sha:
        return True
    if cur_sha != after_sha:
        return False
    return _atomic_write_verified(fpath, orig_bytes, after_sha)


def undo_dedupe_instructions(facade, item: dict[str, Any]) -> bool:
    return _undo_backed_up_file(facade, item)


def plan_skill_listing_items(
    facade,
    scope: dict[str, Any],
    data: dict[str, Any],
    components: dict[str, Any],
    observations: dict[str, Any],
    used_dirs: set[str],
    docs: dict[Any, str],
    activity: dict[str, Any],
    targets,
    prefix_cost,
    already_planned_skills: set[str],
) -> list[dict[str, Any]]:
    """Build zero-loss `trim_skill_listing:<name>` items (disable-model-invocation: true)."""
    if observations.get("incomplete") or int(activity.get("total_requests") or 0) <= 0:
        return []
    listed = observations.get("listed_skills")
    if not listed:
        return []
    listed_set = set(listed)
    at_cap = (observations.get("listing") or {}).get("at_cap")
    skill_info = components.get("skills") or {}
    names = skill_info.get("names") or []
    dir_to_name = skill_info.get("dir_to_name") or {}
    details = components.get("skills_detail") or {}
    mcp_blob = {None: json.dumps(data.get("mcpServers", {}))}

    items: list[dict[str, Any]] = []
    for name in sorted(set(names)):
        if (
            name in already_planned_skills
            or not targets._safe_name(name)
            or names.count(name) != 1
            or name in used_dirs
            or targets._own(facade, name)
            or targets._referenced(docs, name)
            or targets._referenced(mcp_blob, name)
        ):
            continue
        alias = dir_to_name.get(name, name)
        if alias not in listed_set and name not in listed_set:
            continue
        skill_dir = facade.CLAUDE_DIR / "skills" / name
        skill_md = skill_dir / "SKILL.md"
        if (
            skill_dir.is_symlink()
            or not skill_dir.is_dir()
            or not _old_enough(skill_dir)
            or not ia.is_regular_non_symlink(skill_md)
        ):
            continue
        loaded = ia.read_text_and_bytes(skill_md)
        if loaded is None:
            continue
        raw_bytes, text = loaded
        if ia.has_disable_model_invocation(text):
            continue
        alias_match = re.search(r"^name:\s*(.+)$", text, re.M)
        if alias_match:
            actual = alias_match.group(1).strip(" \"'")
            if targets._own(facade, actual) or (actual != name and targets._referenced(docs, actual)):
                continue
        tokens = int((details.get(name) or {}).get("frontmatter_tokens") or 0)
        if tokens <= 0:
            continue
        ups = prefix_cost.expected_units_per_session(facade, activity, tokens)
        cap_note = (
            f" (listing at cap: trim never-used skills together to drop below budget; /{name} stays callable)"
            if at_cap is True
            else f" (zero loss: /{name} stays manually callable)"
        )
        basis = f"0 uses in 30 days, observed in skill listing (~{tokens} tokens/request)"
        if ups is not None:
            basis += f", ~{ups:.1f} units/session"
        basis += cap_note
        items.append({
            "id": "trim_skill_listing:" + name,
            "kind": "trim_skill_listing",
            "label": f"Hide never-used skill {name} from listing (disable-model-invocation: true)",
            "tokens_per_request": tokens,
            "expected_units_per_session": ups,
            "net_usd_month": None,
            "own_cost_usd_month": 0.0,
            "listing_at_cap": at_cap,
            "target_scope": dict(
                scope,
                path=str(skill_md.absolute()),
                sha256=ia.sha256_bytes(raw_bytes),
                identity=_file_identity(skill_md),
            ),
            "basis": basis,
            "undo": "measure.py apply-safe --undo <receipt_id>",
            "default_selected": True,
        })
    return items


def apply_trim_skill_listing(
    facade,
    name: str,
    item: dict[str, Any],
    backup_dir: Path,
    targets,
    *,
    on_before_replace=None,
    on_replaced=None,
) -> dict[str, Any]:
    """Apply `disable-model-invocation: true` to one approved SKILL.md with backup + atomic write."""
    if not targets._safe_name(name) or targets._own(facade, name):
        return {"ok": False}
    target = item.get("target_scope") or {}
    scope = targets.context(facade)
    if any(k in target and target[k] != v for k, v in scope.items()):
        return {"ok": False}
    skill_md = facade.CLAUDE_DIR / "skills" / name / "SKILL.md"
    if str(skill_md.absolute()) != target.get("path"):
        return {"ok": False}
    expected_sha = target.get("sha256")
    expected_id = target.get("identity")
    if not expected_sha or not ia.is_regular_non_symlink(skill_md) or _file_identity(skill_md) != expected_id:
        return {"ok": False}
    dir_st = skill_md.parent.lstat()
    dir_times_ns = [dir_st.st_atime_ns, dir_st.st_mtime_ns]
    before_bytes = skill_md.read_bytes()
    if ia.sha256_bytes(before_bytes) != expected_sha:
        return {"ok": False}
    after_bytes = ia.add_disable_model_invocation(before_bytes)
    if after_bytes is None or after_bytes == before_bytes:
        return {"ok": False}
    after_sha = ia.sha256_bytes(after_bytes)
    bak_path = _write_backup(backup_dir, f"skill-{name}.SKILL.md.bak", before_bytes)
    if callable(on_before_replace):
        on_before_replace(str(bak_path), expected_sha, after_sha, dir_times_ns)
    ok = _atomic_write_verified(
        skill_md, after_bytes, expected_sha, expected_id,
        on_replaced=lambda: on_replaced(str(bak_path), expected_sha, after_sha, dir_times_ns) if callable(on_replaced) else None,
    )
    return {
        "ok": ok,
        "backup_file": str(bak_path),
        "before_sha256": expected_sha,
        "after_sha256": after_sha,
        "dir_times_ns": dir_times_ns,
    }


def undo_trim_skill_listing(facade, item: dict[str, Any]) -> bool:
    ok = _undo_backed_up_file(facade, item)
    if ok:
        dir_times = item.get("dir_times_ns")
        target_path_str = (item.get("target_scope") or {}).get("path")
        if (
            isinstance(dir_times, list)
            and len(dir_times) == 2
            and target_path_str
        ):
            try:
                os.utime(Path(target_path_str).parent, ns=(int(dir_times[0]), int(dir_times[1])))
            except OSError:
                pass
    return ok


def pending_file_was_applied(item: dict[str, Any]) -> bool:
    """Crash-recovery check: True if target file is already at after_sha256 on a pending receipt."""
    target_path_str = (item.get("target_scope") or {}).get("path")
    after_sha = item.get("after_sha256")
    if not target_path_str or not after_sha:
        return False
    fpath = Path(target_path_str)
    if not ia.is_regular_non_symlink(fpath):
        return False
    try:
        return ia.sha256_bytes(fpath.read_bytes()) == after_sha
    except OSError:
        return False
