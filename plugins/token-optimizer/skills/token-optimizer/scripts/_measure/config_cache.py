"""Cache parsed local configuration, while leaving project fallback live.

Also scopes what one status-bar refresh may skip (see skip_cache_scan)."""
import copy
import contextvars
import threading
from contextlib import contextmanager

_cache = {}
_lock = threading.Lock()
_tier = contextvars.ContextVar('status_bar_pricing_tier', default=None)
_skip_scan = contextvars.ContextVar('status_bar_skip_cache_scan', default=False)


class Changed(ValueError):
    """The saved settings are no longer the ones a guarded write was decided on."""


def approval_path(facade):
    """Config writes replace the directory entry, so a link is not its referent."""
    import json
    from config_mutation import _unique_object
    path = facade.CONFIG_PATH
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise Changed('Unsupported plugin configuration path')
    # Normal flag reads fall back to defaults on errors. Cleanup must never
    # interpret a damaged file as an empty configuration and overwrite it.
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        pass
    else:
        if not isinstance(json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object), dict):
            raise Changed('Invalid plugin configuration')
    return str(path.resolve())


def check_path(facade, expected):
    if expected is not None and approval_path(facade) != expected:
        raise Changed('Plugin configuration path changed')


def raw(path):
    try:
        return path.read_bytes()
    except OSError:
        return None


def put(cfg, key, value):
    """Runs under the config lock, on the file as it is now. A function edits it whole."""
    if callable(value):
        value(cfg)
    else:
        cfg[key] = value


def current_tier():
    return _tier.get()


@contextmanager
def pricing_snapshot(facade):
    token = _tier.set(facade._load_pricing_tier())
    try:
        yield
    finally:
        _tier.reset(token)


def cache_scan_skipped():
    return _skip_scan.get()


@contextmanager
def skip_cache_scan():
    """Inside a status-bar refresh or the since-install card, skip the cache-waste transcript scan.

    Its only output is the cache_drop opportunity block, which the status-bar
    payload, savings_headline and the since-install card never read; the
    dashboard and CLI still scan their own window.
    """
    token = _skip_scan.set(True)
    try:
        yield
    finally:
        _skip_scan.reset(token)


def clear():
    with _lock:
        _cache.clear()


def read(path, json_module):
    key_path = str(path)
    try:
        stat = path.stat()
        ident = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        with _lock:
            cached = _cache.get(key_path)
            if cached is None or cached[0] != ident:
                value = json_module.loads(path.read_text(encoding='utf-8'))
                _cache[key_path] = (ident, value if isinstance(value, dict) else {})
            return copy.deepcopy(_cache[key_path][1])
    except (OSError, ValueError, TypeError):
        with _lock:
            _cache.pop(key_path, None)
        return {}


def read_with_project_override(user_path, project_dir, json_module):
    """Merge user settings with project overrides, keyed by file identity, mtime_ns and size."""
    merged = read(user_path, json_module)
    if project_dir is None:
        return merged
    for candidate in (project_dir / '.claude' / 'token-optimizer.json', project_dir / '.token-optimizer.json'):
        override = read(candidate, json_module)
        if override:
            merged.update(override)
            break
    return merged
