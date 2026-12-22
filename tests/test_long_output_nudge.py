"""A long output that repeats gets the note alone, never its own text back."""
import json
import uuid

from test_thrash_guard import _payload, _run_hook


def test_long_output_is_nudged_without_being_handed_back():
    """Past 30,000 characters Claude Code shows its own short preview. Handing the
    unchanged output back could put all of it in front of Claude instead."""
    sid = "test-thrash-" + uuid.uuid4().hex[:8]
    # Lines that share nothing: no compressor has anything to shorten.
    long_out = "\n".join(uuid.uuid5(uuid.NAMESPACE_OID, str(i)).hex for i in range(1800))
    payload = _payload("cat measurements.txt", long_out, sid)
    for _ in range(2):
        _run_hook(payload)
    out = json.loads(_run_hook(payload).stdout)["hookSpecificOutput"]
    assert "3 times" in out["additionalContext"]
    assert len(json.dumps(out.get("updatedToolOutput", ""))) < 30_000
