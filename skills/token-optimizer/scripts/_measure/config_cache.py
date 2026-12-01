"""Cache parsed local configuration, while leaving project fallback live.

Also scopes what one status-bar refresh may skip (see skip_cache_scan)."""
import copy
import contextvars
import threading
from contextlib import contextmanager

# _write_config_flag(key, DELETE) removes the key instead of saving a value.
DELETE = object()
_cache = {}
_lock = threading.Lock()
_tier = contextvars.ContextVar('status_bar_pricing_tier', default=None)
_expected = contextvars.ContextVar('config_write_expected', default={})
_edit = contextvars.ContextVar('config_write_edit', default=None)
_skip_scan = contextvars.ContextVar('status_bar_skip_cache_scan', default=False)


class Changed(ValueError):
    """The saved settings are no longer the ones a guarded write was decided on."""


@contextmanager
def only_if(expected):
    """Writes inside save only while each key in `expected` still holds its [saved, value]."""
    token = _expected.set(expected)
    try:
        yield
    finally:
        _expected.reset(token)


@contextmanager
def editing(edit):
    """A write inside calls edit(cfg) under the config lock instead of saving its own key."""
    token = _edit.set(edit)
    try:
        yield
    finally:
        _edit.reset(token)


def put(cfg, key, value):
    """Runs under the config lock, on the file as it is now."""
    if any([name in cfg, cfg.get(name)] != held for name, held in _expected.get().items()):
        raise Changed(key)
    if _edit.get() is not None:
        _edit.get()(cfg)
    elif value is DELETE:
        cfg.pop(key, None)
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
    """Inside a status-bar refresh, skip the 30-day cache-waste transcript scan.

    Its only output is the cache_drop opportunity block, which the status-bar
    payload and savings_headline never read; the dashboard and CLI still scan.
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
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        with _lock:
            if key not in _cache:
                value = json_module.loads(path.read_text(encoding='utf-8'))
                _cache.clear()
                _cache[key] = value if isinstance(value, dict) else {}
            return copy.deepcopy(_cache[key])
    except (OSError, ValueError, TypeError):
        clear()
        return {}
