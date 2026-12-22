"""Build POSIX adapter rewrites and run them in the complete checkout.

The shell running updated input does not inherit hook environment variables.
Pin the runtime before importing any code that resolves a snapshot directory.
"""
import os
from pathlib import Path
import re
import shlex
import sys


def wrapper_args(command):
    """Reject shell expansion before quoting the literal argv for the host."""
    from devin_hooks import has_shell_expansion

    if len(command) > 16000 or has_shell_expansion(command):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if not args or "=" in args[0]:
        return None
    if args[0] in ("tail", "journalctl", "kubectl", "docker"):
        if any(a.startswith(("--follow", "--watch")) or re.match(r"^-[^-]*[fFw]", a)
               for a in args[1:]):
            return None
    return args


def _python_available():
    """The POSIX recovery CLI needs an executable python3 on PATH."""
    if os.environ.get("PATH") == "":
        return False
    for directory in os.get_exec_path():
        path = os.path.join(directory, "python3")
        if os.path.exists(path) and os.access(path, os.X_OK) and not os.path.isdir(path):
            return True
    return False


def build_command(runtime, command, session=""):
    """Return None if the wrapper or its recovery CLI is unavailable."""
    args = wrapper_args(command)
    if os.name == "nt" or not args:
        return None
    from refetch_fingerprint import measure_py_path

    measure = Path(measure_py_path())
    root = measure.parent
    if not measure.is_absolute() or not _python_available():
        return None
    entry = root / "adapter_bash_compress.py"
    for path in (measure, entry, root / "bash_compress.py", root / "archive_result.py",
                 root / "archive_window.py", root / "_measure/cli.py",
                 root / "_measure/quality_archive.py"):
        if path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK):
            return None
    # Never copy host-provided session text into a shell command.
    import hashlib
    sid = hashlib.sha256(str(session).encode()).hexdigest()[:24] if session else "unknown"
    argv = [sys.executable]
    if runtime == "antigravity":
        argv.extend(["-E", "-s"])
    return shlex.join([*argv, str(entry), runtime, sid, *args])


if __name__ == "__main__":
    if (len(sys.argv) < 4 or sys.argv[1] not in ("antigravity", "copilot", "cursor", "grok")
            or not re.fullmatch(r"[0-9a-f]{24}|unknown", sys.argv[2])):
        sys.exit(2)
    os.environ["TOKEN_OPTIMIZER_RUNTIME"] = sys.argv[1]
    os.environ["CLAUDE_SESSION_ID"] = sys.argv[2]
    del sys.argv[1:3]
    import bash_compress
    bash_compress.main(detach=True)
