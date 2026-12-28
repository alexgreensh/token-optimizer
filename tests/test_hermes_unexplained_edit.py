"""Hermes: a file changed by more than the edit itself is served whole."""
import pytest

from read_delivery_fixture import hermes_after as _delivered, hermes_before as _read
from test_hermes_parity import SCRIPTS, home, plugin  # noqa: F401  shared fixtures


@pytest.mark.parametrize("tool", ["patch", "write_file"])
def test_a_change_the_edit_does_not_explain_serves_the_whole_file(plugin, tmp_path, tool):
    """A formatter ran before the hook. The model never saw what it changed."""
    sid = "sess_read_fmt_" + tool
    src = tmp_path / "module.py"
    before = (SCRIPTS / "spawn_utils.py").read_text(encoding="utf-8")
    src.write_text(before, encoding="utf-8")
    assert _read(plugin, sid, src, "r1") is None
    _delivered(plugin, sid, src, "r1")
    args = {"path": str(src), "old_string": "import", "new_string": "import "} if tool == "patch" else {
        "path": str(src), "content": before + "a=1\n"}
    src.write_text(before + "a = 1  # formatted\n", encoding="utf-8")
    plugin.on_transform_tool_result(tool_name=tool, args=args, result='{"success": true}', task_id="t",
                                    session_id=sid, tool_call_id="p1", status="ok")
    src.write_text(src.read_text(encoding="utf-8") + "extra = 1\n", encoding="utf-8")
    assert _read(plugin, sid, src, "r2") is None
