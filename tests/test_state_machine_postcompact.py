import io
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
import postcompact_note as note


def test_invalid_hook_context_leaves_note_recoverable(tmp_path, monkeypatch):
    assert note.put_aside(tmp_path, "session", "Never rename app.py.",
                          label=note.HEAD, checkpoint_path="", transcript=tmp_path / "missing")
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    response = '{"hookSpecificOutput":{"additionalContext":42}}'

    def run():
        print(response)
        return 0

    assert note.run_with_note({"session_id": "session"}, tmp_path, run) == 0
    assert out.getvalue() == response + "\n"
    assert Path(note.pending_path(tmp_path, "session")).with_suffix(".claimed").is_file()


def test_old_resolver_cannot_settle_the_next_compactions_reread(tmp_path, monkeypatch):
    from contextlib import contextmanager

    import postcompact_reread as reread
    import postcompact_reread_savings as savings

    path = reread.state_path_for(tmp_path, "session")
    entry = {"file_state": reread.FILE_PASSTHROUGH_SMALL}
    old = {"state": reread.SESSION_ACTIVE, "session_id": "session",
           "boundary_key": "old", "generation": 1, "files": {"file": entry}}
    assert reread._atomic_write_json(path, old)
    new = dict(old, boundary_key="new", generation=2)
    lock = reread._session_lock

    @contextmanager
    def compact_before_settlement(*args):
        with lock(*args):
            assert reread._atomic_write_json(path, new)
            yield

    monkeypatch.setattr(reread, "_session_lock", compact_before_settlement)
    assert savings.resolve(None, snapshot_dir=tmp_path)["resolved_zero"] == 0
    assert reread.read_ledger(tmp_path, "session") == new
