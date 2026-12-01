"""H20: a related file's excerpt is redacted before lines are picked, and the block is scrubbed."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
import structure_map
import read_cache
import path_privacy
from _measure import periphery_exposure

TOKEN = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"


def _project(tmp_path):
    (tmp_path / "settings.py").write_text(f'GITHUB_TOKEN = "{TOKEN}"\nDEBUG = True\n')
    (tmp_path / "app.py").write_text("import settings\ndef main():\n    return settings.DEBUG\n")
    return tmp_path


def test_short_credential_in_related_header_is_redacted(tmp_path):
    proj = _project(tmp_path)
    related = structure_map.resolve_one_hop_relationships(str(proj / "app.py"), "python")
    assert related, "fixture must resolve the imported file"
    shown = []
    block = structure_map.build_periphery_skeleton(related, shown_paths=shown)
    assert "settings.py" in block and "DEBUG = True" in block
    assert TOKEN not in block
    assert shown == related


def test_file_is_skipped_when_redaction_fails(tmp_path, monkeypatch):
    proj = _project(tmp_path)
    monkeypatch.setattr(periphery_exposure, "redact_for_cut", lambda text: None)
    shown = []
    assert structure_map.build_periphery_skeleton([str(proj / "settings.py")], shown_paths=shown) == ""
    assert shown == []


def test_custom_rule_spanning_omitted_lines_still_applies(tmp_path, monkeypatch):
    # A rule that needs a line the digest leaves out must still see it.
    body = ["BEGIN_SECRET"] + [f"x{i} = {i}" for i in range(20)] + ["END_SECRET", "LAST = 1"]
    (tmp_path / "conf.rb").write_text("\n".join(body) + "\n")
    import re
    import credential_patterns as cp
    rule = re.compile(r"BEGIN_SECRET.*?END_SECRET", re.S)
    real = cp.redact_credentials
    monkeypatch.setattr(cp, "redact_credentials", lambda t, **k: rule.sub("[CUSTOM]", real(t, **k)))
    block = structure_map.build_periphery_skeleton([str(tmp_path / "conf.rb")])
    assert "BEGIN_SECRET" not in block and "END_SECRET" not in block


def test_outbound_block_is_scrubbed_as_backstop(monkeypatch):
    monkeypatch.setattr(structure_map, "resolve_one_hop_relationships", lambda *a, **k: ["one"])
    def build(paths, shown_paths):
        shown_paths.append(paths[0])
        return f'X = "{TOKEN}"'
    monkeypatch.setattr(structure_map, "build_periphery_skeleton", build)
    monkeypatch.setattr(read_cache, "_additional_context_within_cap", lambda *a: True)
    monkeypatch.setattr(read_cache, "_hook_additional_context_saved", lambda: True)
    monkeypatch.setattr(read_cache, "_arm_periphery_markers", lambda *a: None)
    monkeypatch.setattr(periphery_exposure, "record_exposures", lambda *a: None)
    sent = []
    monkeypatch.setattr(read_cache, "_emit_pretool_response", lambda *a: sent.append(a[2]))
    read_cache._inject_periphery_skeletons("target", "", "python", "s", object(), True, tool_use_id="c")
    assert sent and TOKEN not in sent[0]
    sent.clear()
    monkeypatch.setattr(path_privacy, "redacted", lambda text: None)
    monkeypatch.setattr(read_cache, "redacted", lambda text: None, raising=False)
    read_cache._inject_periphery_skeletons("target", "", "python", "s", object(), True, tool_use_id="c")
    assert sent == []


_FUNCS = "".join(f"def handler_{i}(alpha, beta):\n    total = alpha + beta * {i}\n    return total - alpha\n\n"
                 for i in range(60))
# A redaction false positive here breaks the parse of the redacted source.
_BREAKS_PARSE = '_BUCKET_KEYS = ("in", "out", "cr")\n\n'


def test_raw_map_kept_when_it_holds_no_redacted_value(tmp_path):
    (tmp_path / "big.py").write_text(_BREAKS_PARSE + _FUNCS)
    block = structure_map.build_periphery_skeleton([str(tmp_path / "big.py")])
    assert "(signatures)" in block and "def handler_0(alpha, beta)" in block


def test_raw_map_refused_when_it_would_show_a_redacted_value(tmp_path):
    (tmp_path / "big.py").write_text(
        _BREAKS_PARSE + f'def connect(token="{TOKEN}"):\n    return token\n\n' + _FUNCS)
    assert TOKEN in structure_map.summarize_code_file(tmp_path / "big.py").replacement_text
    block = structure_map.build_periphery_skeleton([str(tmp_path / "big.py")])
    assert "(digest)" in block and TOKEN[:10] not in block


def test_a_related_file_over_the_limit_is_skipped_unread(tmp_path, monkeypatch):
    proj = _project(tmp_path)
    (proj / "big.py").write_text("x = 1\n" * (periphery_exposure.MAX_RELATED_BYTES // 6 + 1))
    seen = []
    real = periphery_exposure.redact_for_cut
    monkeypatch.setattr(periphery_exposure, "redact_for_cut", lambda t: seen.append(len(t)) or real(t))
    shown = []
    block = structure_map.build_periphery_skeleton([str(proj / "big.py"), str(proj / "settings.py")], shown_paths=shown)
    assert "settings.py" in block and "big.py" not in block
    assert shown == [str(proj / "settings.py")] and len(seen) == 1


def _kept(raw, safe, map_text):
    class R:
        eligible, replacement_text = True, map_text
    out = periphery_exposure._raw_map_if_clean(Path("a.py"), raw, safe, "fallback", lambda p, content: R)
    return out is R


def test_raw_map_is_refused_when_it_holds_a_short_or_recased_removed_value():
    raw, safe = 'A = "ab12"; B = "xy99"', 'A = "[X]"; B = "[Y]"'
    assert not _kept(raw, safe, "def f(v='ab12')") and not _kept(raw, safe, "def f(v='xy99')")
    assert not _kept('P = "MySecret123"', 'P = "[X]"', "def mysecret123()")
    assert _kept(raw, safe, "def f(v)")
