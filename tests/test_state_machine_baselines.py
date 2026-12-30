from pathlib import Path
from types import SimpleNamespace


def test_session_start_skips_audit_offer_after_recorded_trim(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_ROUTING", "0")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    import hook_lifecycle
    from _measure import structural_ledger

    snap = tmp_path / "snapshots"
    ctx = SimpleNamespace(
        runtime="claude", SNAPSHOT_DIR=snap, CHECKPOINT_DIR=tmp_path / "checkpoints",
        consent_granted=lambda: True, is_cowork=lambda: False,
    )
    monkeypatch.setattr(hook_lifecycle.hook_context, "build_context", lambda runtime: ctx)
    monkeypatch.setattr(hook_lifecycle.hook_context, "mark_ran_this_session", lambda *args: None)
    monkeypatch.setattr(hook_lifecycle, "_ensure_health_fast", lambda *args, **kwargs: [])
    monkeypatch.setattr(hook_lifecycle, "_observe_setup_budget_fast", lambda *args: None)
    monkeypatch.setattr(hook_lifecycle, "_codemap_hint_fast", lambda *args: "")
    messages = []
    monkeypatch.setattr(hook_lifecycle.hook_context, "emit_hook_stdout_envelope",
                        lambda message, event: messages.append(message))

    trim = structural_ledger.make_trim("skills", "example", "", 100, 50,
                                       "2026-12-30T00:00:00Z", "audit_action")
    assert structural_ledger.record_trim(snap, trim)
    assert hook_lifecycle.handle_session_start({"session_id": "example"}) == 0

    assert (snap / "once-audit-offer.json").is_file()
    assert messages == [""]


def test_failed_structural_capture_can_retry(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    from _measure import structural_ledger

    original = structural_ledger.json.dump

    def fail_during_write(record, stream):
        stream.write("{")
        raise OSError("disk full")

    stamp = "2026-12-30T00:00:00Z"
    with monkeypatch.context() as patch:
        patch.setattr(structural_ledger.json, "dump", fail_during_write)
        try:
            structural_ledger.capture_install_baseline(tmp_path, {}, stamp)
        except OSError as error:
            assert str(error) == "disk full"
        else:
            raise AssertionError("capture did not surface the write failure")

    assert structural_ledger.json.dump is original
    assert structural_ledger.capture_install_baseline(tmp_path, {}, stamp)
    saved = tmp_path / structural_ledger.BASELINE_FILE
    assert structural_ledger.json.loads(saved.read_text())["immutable"] is True
