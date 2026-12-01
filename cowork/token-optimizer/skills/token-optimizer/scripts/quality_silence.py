"""Doctor row: why the status bar can show "Quality --" (#377).

Every reason below leaves the bar at "--" for good without a word anywhere the
user looks. Read-only except for one probe file created and removed in an
existing score folder. Never raises, never changes the doctor score.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROW = "Quality score"
_MIN_PYTHON = (3, 9)


def transcript_hash(filepath):
    """Names one exact transcript without storing its path. statusline.js hashes
    the path the host gives it the same way; another spelling shows no score."""
    import hashlib
    text = str(filepath).replace('\\', '/')
    return hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()[:32]


def _short(path):
    """A path fit to paste in public: HOME shown as ~."""
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text.startswith((home + "/", home + "\\")) or text == home else text


def _settings_reasons(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    found = []
    if data.get("disableAllHooks") is True:
        found.append(f"disableAllHooks is on in {_short(path)}")
    plugins = data.get("enabledPlugins")
    for name, on in (plugins.items() if isinstance(plugins, dict) else ()):
        if on is False and str(name).startswith("token-optimizer@"):
            found.append(f"the plugin is switched off in {_short(path)}")
    return found


def _folder_reason(folder):
    folder, probe = Path(folder), None
    said = f"the score folder {_short(folder)} cannot be written "
    if folder.is_symlink():
        return f"the score folder {_short(folder)} is a link, so writing there was not tried"
    if not folder.exists():
        # The first score makes it; look no further than the folder it goes in.
        parent = folder.parent
        return said + "(no access)" if parent.exists() and not os.access(parent, os.W_OK) else None
    try:
        fd, probe = tempfile.mkstemp(prefix=".doctor-", dir=str(folder))
        os.close(fd)
    except OSError as exc:
        return said + f"({exc.strerror or type(exc).__name__})"
    finally:
        if probe:
            try:
                os.unlink(probe)
            except OSError:
                pass
    return None


def _hook_python_reason(launcher):
    """Ask the hooks' own launcher which Python it starts."""
    bash = shutil.which("bash")
    if os.name == "nt" or bash is None or not Path(launcher).is_file():
        return None  # nothing proven either way
    code = "import sys;print('py=%d.%d' % sys.version_info[:2], sys.executable)"
    try:
        out = subprocess.run([bash, str(launcher), "-c", code], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=10).stdout.strip()
    except subprocess.TimeoutExpired:
        return "finding Python took over 10 seconds, longer than Claude Code waits for a hook"
    except OSError:
        return None
    if not out.startswith("py="):
        return "the hooks found no working Python 3 (fix: set TOKEN_OPTIMIZER_PYTHON=/path/to/python3)"
    version, _, exe = out[3:].partition(" ")
    try:
        old = tuple(int(x) for x in version.split(".")) < _MIN_PYTHON
    except ValueError:
        return None
    if old:
        return (f"the hooks start Python {version} ({_short(exe)}), 3.9 or newer is needed "
                "(fix: set TOKEN_OPTIMIZER_PYTHON=/path/to/python3)")
    return None


def _newest_score_age(folder):
    times = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith("quality-cache-") and entry.name.endswith(".json"):
                    try:
                        times.append(entry.stat().st_mtime)
                    except OSError:
                        continue  # deleted meanwhile
    except OSError:
        return None
    return time.time() - max(times) if times else None


def rows(facade):
    """[(status, name, detail)]: one row, every reason found named in it."""
    try:
        if facade._is_foreign_runtime() or facade.detect_runtime() != "claude":
            return []
        folder = facade.QUALITY_CACHE_DIR
        root = Path(__file__).resolve().parents[3]
        reasons = _settings_reasons(facade.SETTINGS_PATH)
        reasons += [r for r in (_folder_reason(folder),
                                _hook_python_reason(root / "hooks" / "python-launcher.sh")) if r]
        if reasons:
            return [("WARN", ROW, 'the bar shows "--" because ' + "; ".join(reasons))]
        age = _newest_score_age(folder)
        if age is None:
            return [("WARN", ROW, f"no score has ever been written in {_short(folder)}. "
                     "Send one prompt, then run doctor again")]
        hours = int(max(0.0, age) // 3600)
        return [("OK", ROW, "last written " + (f"{hours}h ago" if hours else "within the hour"))]
    except Exception:
        return []
