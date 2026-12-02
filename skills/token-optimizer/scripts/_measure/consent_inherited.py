"""Whether the hook consent gate already reads an opt-out, so a welcome must not grant."""
import importlib.util
from pathlib import Path


def gate_says_off():
    """True when hooks/run.py's gate returns False. It returns False only for an
    explicit opt-out, its own runtime's or one inherited from another install,
    so a first welcome still grants. No gate file, or any error: False."""
    try:
        run_py = Path(__file__).resolve().parents[4] / "hooks" / "run.py"
        if not run_py.is_file():
            return False
        spec = importlib.util.spec_from_file_location("_to_run_consent_welcome", run_py)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        return gate._check_consent(run_py.parent.parent) is False
    except Exception:
        return False
