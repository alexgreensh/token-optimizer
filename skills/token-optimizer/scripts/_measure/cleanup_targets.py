"""Resolve approval targets without putting configuration secrets in plans or receipts."""
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from itertools import chain
from pathlib import Path

from config_mutation import _same, _unique_object, move_mcp
from . import structural_ledger


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _json(raw):
    data = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise ValueError('invalid configuration')
    return data


class MissingSettings(FileNotFoundError):
    """A validated profile has no settings file yet."""


def context(facade):
    from runtime_env import _codex_plugin_env_signal, detect_runtime
    runtime = getattr(facade, 'detect_runtime', detect_runtime)()
    if _codex_plugin_env_signal():
        raise ValueError('Codex plugin cannot approve Claude cleanup')
    profile = facade.CLAUDE_DIR.resolve(strict=True)
    override = os.environ.get('CLAUDE_CONFIG_DIR', '').strip()
    if override:
        candidate = Path(override).expanduser()
        if (not candidate.is_absolute() or candidate.is_symlink()
                or candidate.resolve(strict=True) != profile):
            raise ValueError('profile override is unavailable')
    if runtime != 'claude' or facade.SETTINGS_PATH.absolute() != (facade.CLAUDE_DIR / 'settings.json').absolute():
        raise ValueError('wrong runtime or settings source')
    try:
        settings = facade.SETTINGS_PATH.resolve(strict=True)
    except FileNotFoundError as exc:
        # A new profile can have no settings yet. A dangling link is still an error.
        if facade.SETTINGS_PATH.is_symlink():
            raise
        raise MissingSettings(exc.errno, exc.strerror, exc.filename) from exc
    return dict(runtime=runtime, profile=str(profile), project=str(Path.cwd().resolve()),
                settings=str(settings))


def snapshot(facade):
    scope = context(facade)
    raw = facade.SETTINGS_PATH.read_bytes()
    return dict(scope, settings_sha256=digest(raw)), _json(raw)


def _identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino, info.st_mode]


def _tree(path):
    """Include hidden files. A nested link or unreadable entry makes equality uncertain."""
    if path.is_symlink() or not path.is_dir() or not (path / 'SKILL.md').is_file():
        raise ValueError('linked or missing skill')
    entries = []
    def visit(folder):
        for child in sorted(folder.iterdir()):
            mode = child.lstat().st_mode
            key = str(child.relative_to(path))
            if stat.S_ISDIR(mode):
                entries.append([key, mode, None])
                visit(child)
            elif stat.S_ISREG(mode):
                entries.append([key, mode, digest(child.read_bytes())])
            else:
                raise ValueError('unsupported skill file')
    visit(path)
    return digest(json.dumps(entries).encode())


def link_advice(facade):
    skills = facade.CLAUDE_DIR / 'skills'
    if not skills.is_dir() or skills.is_symlink():
        return []
    names = [p.name for p in skills.iterdir() if p.is_symlink() and not p.exists()
             and _safe_name(p.name) and not _own(facade, p.name)]
    if not names:
        return []
    return [f'Check unavailable links in {skills}: {json.dumps(sorted(names), ensure_ascii=False)}. '
            'Reconnect missing volumes first. Preview one link with measure.py apply-safe --link NAME. '
            'Approve only that link using its token. Keep the receipt for undo.']


def _safe_name(name):
    return (isinstance(name, str) and name not in ('', '.', '..') and name.isprintable()
            and not any(c in name for c in '/\\') and Path(name).name == name)


def _own(facade, name):
    return (name.lower().split(':')[-1].startswith(('token-optimizer', 'token-coach',
            'token-dashboard', 'fleet-auditor', 'resume-checkpoint'))
            or getattr(facade, '_is_own_tool_skill', lambda n: False)(name))


def _plugins(facade, data):
    registry = facade.CLAUDE_DIR / 'plugins' / 'installed_plugins.json'
    try:
        plugins = _json(registry.read_bytes())['plugins']
    except FileNotFoundError:
        return
    enabled = data.get('enabledPlugins')
    for key, entries in plugins.items():
        if enabled is not None and not enabled.get(key):
            continue
        for entry in entries:
            root = entry.get('installPath')
            if not root or not Path(root).is_absolute():
                raise ValueError('unresolved installation')
            project = entry.get('projectPath')
            if project and Path(project).resolve() != Path.cwd():
                continue
            yield Path(root).resolve(strict=True)


_SCRIPT_EXTS = frozenset({'.md', '.py', '.sh', '.bash', '.zsh', '.js', '.ts', '.mjs', '.cjs', '.json'})


_PART_CHARS = 1_000_000


def _by_width(texts):
    """The lines of `texts` in parts, each with only 1, 2 or 4 byte characters.

    One emoji makes Python store its whole string with 4 bytes per character, and the
    instructions of all projects together are tens of MB. No name spans a line end, so
    a search over the parts finds what a search over one joined text would."""
    held = {1: [], 2: [], 4: []}
    size = dict.fromkeys(held, 0)
    for text in texts:
        for line in (text,) if text.isascii() else text.split('\n'):
            top = '' if line.isascii() else max(line)
            width = 1 if top <= '\xff' else 2 if top <= '\uffff' else 4
            held[width].append(line)
            size[width] += len(line)
            if size[width] >= _PART_CHARS:
                yield '\n'.join(held[width])
                held[width], size[width] = [], 0
    for lines in held.values():
        if lines:
            yield '\n'.join(lines)


def _file_text(path):
    if path.is_file() and path.stat().st_size <= 512 * 1024:
        return path.read_text(encoding='utf-8', errors='replace')
    return None


def _file_texts(paths, strict):
    for path in paths:
        try:
            text = _file_text(path)
        except OSError:
            if strict:
                raise
            continue
        if text is not None:
            yield text


def dependencies(facade, data, *, strict=False):
    """Index instructions, hooks, scripts, and project memories. Exclude a skill's own definition.

    Covers every project this profile knows, because what a caller removes is
    global. ``strict`` raises when an existing file cannot be read.
    Returns {owner: text}. The key None holds the settings and CLAUDE files of this profile
    and project as one text (the skill list looks for settings.json in it). All else comes in
    parts under (owner, number): a skill's files under its name, the rest under ''.
    """
    from . import instruction_reach, project_md_walk
    documents = []
    if isinstance(data, dict) and data.get('hooks'):
        documents.append(json.dumps(data['hooks'], ensure_ascii=False))
    project = Path.cwd()
    roots = [facade.CLAUDE_DIR, project / '.claude', *_plugins(facade, data)]
    files = [(None, project / 'CLAUDE.md'), (None, project / 'CLAUDE.local.md')]
    home = getattr(facade, 'HOME', None)
    if home:
        files.append((None, home / 'CLAUDE.md'))
    homes = project_md_walk.homes(facade) if home else ()
    # Match the audit's three project ancestors and its home exclusions.
    for parent in list(project.parents)[:3]:
        if homes and project_md_walk.is_home(facade, parent, homes):
            continue  # The global profile and HOME are handled separately.
        files.extend((None, parent / name) for name in ('CLAUDE.md', 'CLAUDE.local.md', '.claude/CLAUDE.md'))
    for root in roots:
        files.append((None, root / 'CLAUDE.md'))
        for cfg in ('settings.json', 'settings.local.json', 'hooks/hooks.json'):
            files.append((None, root / cfg))
        for folder in ('skills', 'commands', 'agents', 'rules', 'hooks', 'scripts'):
            base = root / folder
            if not base.is_dir():
                continue
            for child in base.iterdir():
                # A byte-identical plugin copy can name itself in its own frontmatter.
                owner = child.name if folder == 'skills' and root != project / '.claude' else ''
                if child.is_dir():
                    for path in child.rglob('*'):
                        if path.is_file() and path.suffix.lower() in _SCRIPT_EXTS:
                            files.append((owner, path))
                elif child.is_file() and child.suffix.lower() in _SCRIPT_EXTS:
                    files.append((owner, child))
    # Other projects' memory files inside the active Claude profile can reference global skills.
    proj_root = facade.CLAUDE_DIR / 'projects'
    if proj_root.is_dir():
        for pdir in proj_root.iterdir():
            mem_dir = pdir / 'memory'
            if mem_dir.is_dir():
                for path in mem_dir.glob('*.md'):
                    files.append(('', path))
    seen, parts = set(), {'': []}
    for owner, path in files:
        claude = path.name.startswith('CLAUDE')
        if owner or (owner == '' and not claude):
            parts.setdefault(owner, []).append(path)
            if not claude:
                continue
        try:
            text = _file_text(path)
            if text is not None:
                if not owner:
                    documents.append(text)
                if claude:
                    documents.extend(instruction_reach.imported_text(path, text, seen))
        except OSError:
            if strict:
                raise
    docs = {None: '\n'.join(documents)}
    skip = [h for h in (home, facade.CLAUDE_DIR) if h]
    for owner, paths in parts.items():
        texts = _file_texts(paths, strict)
        if not owner:
            texts = chain(texts, instruction_reach.other_project_text(facade, strict=strict, skip=skip))
        docs.update(((owner, n), part) for n, part in enumerate(_by_width(texts)))
    return docs


def _referenced(docs, name, mcp=False):
    from . import usage_evidence
    if mcp:
        norm_key = usage_evidence.mcp_match_key(name)
        pattern = r'mcp__' + re.escape(normalize(name)) + r'__'
        if any(re.search(pattern, text, re.I) for text in docs.values()):
            return True
        if norm_key:
            for text in docs.values():
                for m in re.finditer(r'mcp__([A-Za-z0-9_.:-]+?)__', text):
                    if usage_evidence.mcp_match_key(m.group(1)) == norm_key:
                        return True
        return False
    else:
        pattern = r'(?<![\w-])' + re.escape(name) + r'(?![\w-])'
        return any(re.search(pattern, text, re.I) for owner, text in docs.items()
                   if (owner[0] if isinstance(owner, tuple) else owner) != name)


def skill_target(facade, name, scope, data, docs, *, duplicate=False, broken=False):
    if not _safe_name(name) or _own(facade, name) or _referenced(docs, name):
        return None
    if _referenced({None: json.dumps(data.get('mcpServers', {}))}, name):
        return None
    path = facade.CLAUDE_DIR / 'skills' / name
    if path.parent.is_symlink() or path.parent.resolve() != Path(scope['profile']) / 'skills':
        return None
    target = dict(scope, path=str(path.absolute()), identity=_identity(path))
    if broken:
        if not path.is_symlink():
            return None
        link = os.readlink(path)
        try:
            path.stat()
        except FileNotFoundError:
            if not any(_own(facade, part) for part in Path(link).parts):
                return dict(target, sha256=digest(os.fsencode(link)), link=link)
        return None
    if path.is_symlink():
        return None
    target['sha256'] = _tree(path)
    text = (path / 'SKILL.md').read_text(encoding='utf-8')
    alias = re.search(r'^name:\s*(.+)$', text, re.M)
    if alias:
        actual = alias.group(1).strip(' "\'')
        if _own(facade, actual) or (actual != name and _referenced(docs, actual)):
            return None
    if duplicate:
        copies = [root / 'skills' / name for root in _plugins(facade, data)
                  if (root / 'skills' / name).is_dir()]
        if len(copies) != 1 or copies[0].resolve() == path.resolve() or _tree(copies[0]) != target['sha256']:
            return None
        target.update(peer=str(copies[0].resolve()), peer_identity=_identity(copies[0]))
    return target


def normalize(name):
    return re.sub(r'[^A-Za-z0-9_-]', '_', name)


def server_identity(entry):
    return digest(json.dumps(entry, sort_keys=True).encode())


def server_target(facade, name, scope, data, docs, inventory):
    """A name alone never proves that a project sample came from settings.json."""
    if (not _safe_name(name) or _own(facade, name) or _referenced(docs, name, mcp=True)
            or name in data.get('_disabledMcpServers', {}) or inventory.get('sources_skipped')):
        return None
    entry = data.get('mcpServers', {}).get(name)
    sources = inventory.get('server_sources', {})
    if (not isinstance(entry, dict) or entry.get('alwaysLoad') or entry.get('disabled')
            or sources.get(name) != str(facade.SETTINGS_PATH) + ':mcpServers'
            or inventory.get('server_scopes', {}).get(name) != 'user'
            or normalize(name) in inventory.get('ambiguous_servers', [])
            or sum(normalize(n) == normalize(name) for n in sources) != 1):
        return None
    return dict(scope, path=scope['settings'], sha256=scope['settings_sha256'],
                identity=server_identity(entry))


def move_server(facade, name, original, target, action, expected_sha256, *,
                settings_replaced=None, keep_disabled_map=False):
    """Permit earlier approved moves in the same batch, never an unrelated write."""
    scope = context(facade)
    if not target or scope['settings'] != target['path']:
        return False
    if any(key in target and target[key] != value for key, value in scope.items()):
        return False
    raw = facade.SETTINGS_PATH.read_bytes()
    data = _json(raw)
    if not _same(data, original) or digest(raw) != expected_sha256:
        return False
    src, dest = ('mcpServers', '_disabledMcpServers')
    if action == 'enable':
        src, dest = dest, src
    entry = data.get(src, {}).get(name)
    if not isinstance(entry, dict) or server_identity(entry) != target['identity']:
        return False
    if action == 'disable':
        docs = dependencies(facade, data)
        scope['settings_sha256'] = expected_sha256
        if not server_target(facade, name, scope, data, docs, facade.count_mcp_tools_and_servers()):
            return False
    if not move_mcp(facade, action, name, expected_path=target['path'],
                    expected_sha256=expected_sha256, expected_server=entry,
                    settings_replaced=settings_replaced, keep_disabled_map=keep_disabled_map):
        return False
    original.setdefault(dest, {})[name] = original[src].pop(name)
    if action == 'enable' and not original[src] and not keep_disabled_map:
        del original[src]
    return True


@contextmanager
def receipt_lock(facade):
    """A kernel lock survives slow scans and is released even on a hard crash."""
    folder = facade.SNAPSHOT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / '.apply-safe.lock', os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def archive_path(facade, name, receipt_id):
    if not _safe_name(name) or not re.fullmatch('[0-9a-f]{32}', receipt_id):
        raise ValueError('invalid archive path')
    root = facade.CLAUDE_DIR / '_backups'
    folder = root / ('skills-archived-' + receipt_id)
    if root.is_symlink() or folder.is_symlink():
        raise ValueError('linked backup directory')
    return folder / name


def _matches(path, target):
    if not os.path.lexists(path) or _identity(path) != target['identity']:
        return False
    if 'link' in target:
        return path.is_symlink() and os.readlink(path) == target['link']
    return _tree(path) == target['sha256']


def _move_exclusive(source, dest):
    """Even an empty directory created after the occupancy check must survive."""
    if os.name == 'nt':
        os.rename(source, dest)  # Windows never replaces an existing destination.
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(dest)
    if sys.platform == 'darwin':
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError('exclusive rename unavailable')
    if result != 0:
        raise OSError(ctypes.get_errno(), 'exclusive rename failed')


def move_skill(facade, row, receipt_id, restore=False):
    """Move the exact directory or link itself. Never follow a link into its target."""
    name = row['id'].split(':', 1)[1]
    target = row['target_scope']
    link = row['kind'] == 'broken_link'
    archive_path(facade, name, receipt_id)  # Refuse linked ancestors before creating the lease.
    with facade._skill_mgmt_lock() as acquired:
        if not acquired:
            return False
        live = facade.CLAUDE_DIR / 'skills' / name
        archive = archive_path(facade, name, receipt_id)
        if (str(live.absolute()) != target['path'] or live.parent.is_symlink()
                or row['archive'] != str(archive) or _own(facade, name)):
            return False
        if restore:
            if not os.path.lexists(archive):
                return _matches(live, target)
            src, dst = archive, live
        else:
            scope, data = snapshot(facade)
            docs = dependencies(facade, data)
            if skill_target(facade, name, scope, data, docs, duplicate=row['kind'] == 'duplicate_skill',
                            broken=link) != target:
                return False
            archive.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            src, dst = live, archive
        if os.path.lexists(dst) or not _matches(src, target):
            return False
        if link and not restore and live.exists():
            return False
        _move_exclusive(src, dst)
        if not _matches(dst, target) or os.path.lexists(src):
            return False
        if not link:
            structural_ledger.record_skill_action('restore' if restore else 'archive', name, dst, facade)
        return True
