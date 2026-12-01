"""Bare file names in outlines, digests and notes show no credential; keys stay raw.

Secrets are assembled at runtime (push protection scans test files).
Run: python3 -m pytest tests/test_path_privacy_names.py -q
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

AWS = "AKIA" + "Q7ZK3M9XW2PL5RTV"
GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
NAMES = [AWS, GH]


def _clean(text):
    text = str(text).lower()
    assert not [s for s in NAMES if s.lower() in text], "credential leaked: %r" % text


MARKDOWN = "".join("## Section %d\n\nbody text of the section\n\n" % n for n in range(60))
JSON = json.dumps({"key%d" % n: {"a": n} for n in range(60)}, indent=2)
YAML = "".join("key%d:\n  a: %d\n" % (n, n) for n in range(60))
TOML = "".join("[section%d]\na = %d\n" % (n, n) for n in range(60))


@pytest.mark.parametrize("name", NAMES + ["app"])
@pytest.mark.parametrize("ext,text,label", [
    (".md", MARKDOWN, "Markdown outline for "), (".json", JSON, "JSON structure for "),
    (".yaml", YAML, "YAML key tree for "), (".toml", TOML, "TOML structure for ")],
    ids=["md", "json", "yaml", "toml"])
def test_structure_map_outline_names_no_secret(name, ext, text, label):
    import structure_map
    result = structure_map.summarize_code_source(text, file_path="/x/" + name + ext)
    assert label in result.replacement_text, result
    _clean(result.replacement_text)
    assert name != "app" or label + "app" + ext in result.replacement_text
    assert result.file_path == "/x/" + name + ext  # the key stays raw


@pytest.mark.parametrize("name", NAMES + ["app"])
@pytest.mark.parametrize("text", ["", "one\ntwo\n"], ids=["empty", "two"])
def test_digest_fallback_names_no_secret(name, text):
    import structure_map
    for out in (structure_map._render_digest(source=text, file_path="/x/" + name + ".py", line_count=2),
                structure_map._render_digest_lines(path="/x/" + name + ".py", line_count=2)[0]):
        _clean(out)
        assert name != "app" or "digest fallback for app.py" in out


@pytest.mark.parametrize("name", NAMES + ["app"])
def test_periphery_skeleton_names_no_secret(tmp_path, name):
    from _measure import periphery_exposure
    path, shown = str(tmp_path / (name + ".py")), []
    Path(path).write_text("def f(): ...\n")
    out = periphery_exposure.build([path], 3, 9000, lambda p, **_: SimpleNamespace(
        replacement_text="def f(): ...", replacement_type="skeleton"), shown)
    _clean(out)
    assert "# periphery: " in out and shown == [path]
    assert name != "app" or "# periphery: app.py (skeleton)" in out


@pytest.mark.parametrize("name", NAMES + ["app"])
def test_unchanged_cat_note_names_no_secret(tmp_path, name):
    import pipe_file_compress
    note = pipe_file_compress._unchanged_note(str(tmp_path / (name + ".py")), 3, 40)
    _clean(note)
    assert "is unchanged since your earlier full read in this session.]" in note
    assert name != "app" or "[Token Optimizer: app.py (3 lines, lines 1-3, 40 bytes)" in note


@pytest.mark.parametrize("written", [True, False])
@pytest.mark.parametrize("name", NAMES + ["app"])
def test_refresh_message_names_no_secret(name, written):
    import reset_epoch
    message = reset_epoch.refresh_message("/x/" + name + ".py", written)
    _clean(message)
    assert name != "app" or message.endswith(": /x/app.py")
