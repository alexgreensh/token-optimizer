import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import time


def test_promotion_cannot_write_while_tripwire_lease_is_busy(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setenv("HOME", str(tmp_path))
    from _measure import trends

    @contextmanager
    def busy():
        yield False

    writes = []
    facade = SimpleNamespace(
        _tripwire_lock=busy,
        _read_tripwire_sidecar=lambda: {"demoted": [["python", "64-256KB"]]},
        _write_tripwire_sidecar=lambda *args, **kwargs: writes.append((args, kwargs)),
        time=time,
        sys=sys,
    )
    monkeypatch.setattr(trends._compat, "facade", lambda: facade)
    assert trends.cohorts_promote(["python:64-256KB"]) == 0
    assert writes == []
