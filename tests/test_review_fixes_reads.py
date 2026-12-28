"""A shortened or refused Read never misleads, and never earns more than it saved.

One test per finding (R1 to R6) of the review of the merged build. Synthetic
files only.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import delta_diff  # noqa: E402
import structure_map  # noqa: E402

SID = "c0ffee11-2222-4333-8444-555566667788"


@pytest.fixture()
def rc(monkeypatch, tmp_path):
    for key, value in (("TOKEN_OPTIMIZER_RUNTIME", "claude"), ("HOME", tmp_path), ("USERPROFILE", tmp_path),
                       ("CLAUDE_CONFIG_DIR", tmp_path / ".claude"), ("TOKEN_OPTIMIZER_SNAPSHOT_DIR", tmp_path / "snap"),
                       ("TOKEN_OPTIMIZER_BIG_NONCODE_READ", "1")):
        monkeypatch.setenv(key, str(value))
    before = {name: sys.modules.pop(name, None) for name in ("read_cache", "session_store")}
    mod = importlib.import_module("read_cache")
    mod.out, mod.credits, receipts = [], [], set()
    monkeypatch.setattr(mod, "_emit_pretool_response", lambda *a, **k: mod.out.append(a))

    def credit(kind, tokens, *_a, receipt=None, **_k):
        if tokens and receipt not in receipts:
            mod.credits.append((kind, tokens))
            receipts.update([receipt] if receipt else [])
        return True
    monkeypatch.setattr(mod, "_log_savings_event", credit)
    yield mod
    for name, module in before.items():  # later files still hold the copies from before
        sys.modules.pop(name, None)
        if module is not None:
            sys.modules[name] = module


class Session:
    def __init__(self, rc, tmp_path):
        self.rc, self.n, self.transcript = rc, 0, tmp_path / "t.jsonl"
        self.transcript.write_text("")

    def row(self, kind, ident, parent, content):
        with self.transcript.open("a") as fh:
            fh.write(json.dumps({"type": kind, "uuid": ident, "parentUuid": parent,
                                 "message": {"role": kind, "content": content}}) + "\n")

    def _payload(self, tool, **args):
        return {"session_id": SID, "transcript_path": str(self.transcript), "tool_name": tool,
                "tool_use_id": f"toolu_{self.n}", "tool_input": args}

    def ask(self, path):
        """One full Read. Returns the hook's denial, or None when the host reads."""
        self.n += 1
        self.rc.out.clear()
        self.rc.handle_read(self._payload("Read", file_path=str(path)), "soft_block", True)
        return self.rc.out[-1] if self.rc.out and self.rc.out[-1][0] == "deny" else None

    def read(self, path):
        assert self.ask(path) is None
        from read_delivery import confirm_read
        confirm_read({**self._payload("Read", file_path=str(path)), "hook_event_name": "PostToolUse",
                      "tool_response": {"file": {"content": path.read_text()}}})

    def edited(self, path, old, new, tool="Edit", **args):
        self.rc.handle_invalidate(self._payload(tool, file_path=str(path), old_string=old, new_string=new, **args), True)


@pytest.fixture()
def session(rc, tmp_path):
    return Session(rc, tmp_path)


def _python(path, functions=12, lines=30):
    path.write_text("import os\n\n" + "".join(
        f"def func_{i}(alpha, beta={i}):\n" + "".join(f"    value_{j} = alpha * {i * j}  # step {j}\n" for j in range(lines))
        + "    return value_0\n\n" for i in range(functions)))
    return path


# R1 -----------------------------------------------------------------------

def _ts(literal):
    def fn(name):
        return f"export function {name}(a: number): number {{\n" + "".join(f"  const {name}{j} = compute{j}(a) + {j};\n" for j in range(40)) + "  return a;\n}\n\n"
    return fn("parseInvoice") + f"const PLACEHOLDER = {literal};\n\n" + "".join(map(fn, ("applyDiscount", "refundPayment")))


@pytest.mark.parametrize("literal", [
    "/ab+/g", r"/\{(\w+)/g", "/`/g", "/[/{]/", "/'/", "`a ${b ? `{` : '}'} c`", "a / b / c", "'{'", '"\\"{"', "/* { */ 1",
])
def test_no_literal_hides_the_functions_after_it(literal):
    result = structure_map.summarize_js_ts_source(_ts(literal), file_path="billing.ts")
    assert result.eligible, result
    for name in ("parseInvoice", "applyDiscount", "refundPayment"):
        assert name in result.replacement_text


def test_an_outline_that_lost_count_is_not_served():
    broken = _ts("1").replace("  return a;\n}\n", "  return a;\n", 1)
    assert not structure_map.summarize_js_ts_source(broken, file_path="billing.ts").eligible


@pytest.mark.parametrize("source", ["a /* x */ b\n", "f(`x\r\ny`)\r\n", "x = '\u2028' / 2\n", "<A b={x} /> {c}\n"])
def test_blanking_keeps_every_position(source):
    from js_ts_strip import strip_comments_and_strings
    clean = strip_comments_and_strings(source)
    assert len(clean) == len(source) and len(clean.splitlines()) == len(source.splitlines())


# R2 -----------------------------------------------------------------------

@pytest.mark.parametrize("rewind", [False, True])
def test_a_read_that_rewind_removed_is_not_already_in_context(session, tmp_path, rewind):
    path = _python(tmp_path / "billing.py")
    session.row("user", "u1", None, "hello")
    session.row("assistant", "a1", "u1", [{"type": "text", "text": "hi"}])
    session.read(path)
    session.row("assistant", "a2", "a1", [{"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}])
    session.row("user", "r2", "a2", [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "..."}])
    session.row("user", "u3", "a1" if rewind else "r2", "explain billing.py")
    assert (session.ask(path) is None) is rewind


# R3 -----------------------------------------------------------------------

def test_an_ignored_file_earns_one_read_at_most(session, tmp_path, monkeypatch):
    monkeypatch.setattr(session.rc, "_is_contextignored", lambda _p: True)
    for name, size, low, high in (("small.log", 60_000, 1, 25_000), ("mid.log", 200_000, 24_000, 25_000), ("huge.log", 5_000_000, 0, 0)):
        path = tmp_path / name
        path.write_text(("x" * 99 + "\n") * (size // 100))
        session.rc.credits.clear()
        assert all(session.ask(path) for _ in range(3))
        assert low <= sum(t for _k, t in session.rc.credits) <= high, name


def test_a_preview_earns_no_more_than_the_host_would_have_read(session, tmp_path):
    for rows, low, high in ((1800, 1, 25_000), (12_000, 0, 0)):
        path = tmp_path / f"rows{rows}.csv"
        path.write_text("id,name,amount\n" + "".join(f"{i},customer number {i},{i * 3}\n" for i in range(rows)))
        session.rc.credits.clear()
        assert session.ask(path)
        assert low <= sum(t for _k, t in session.rc.credits) <= high, rows


# R4 -----------------------------------------------------------------------

def test_a_diff_never_glues_the_last_lines_together():
    base = "".join(f"key_{i}: {i}\n" for i in range(20))
    text, _ = delta_diff.compute_delta(base + "timeout: 30", base + "timeout: 45", "c.yaml")
    assert "-timeout: 30" in text.splitlines() and "+timeout: 45" in text.splitlines()
    assert text.count("\\ No newline at end of file") == 2
    text, _ = delta_diff.compute_delta(base + "a\n", base + "b\n", "c.yaml")
    assert "No newline" not in text


# R5 -----------------------------------------------------------------------

@pytest.mark.parametrize("formatter", [False, True])
def test_a_formatter_change_is_not_hidden_from_the_next_diff(session, tmp_path, formatter):
    path = _python(tmp_path / "billing.py")
    session.read(path)
    text = path.read_text().replace("return value_0\n\ndef func_1(", "return value_1\n\ndef func_1(")
    if formatter:
        text = text.replace("def func_5(alpha, beta=5)", "def func_5(alpha, gamma=5)")
    path.write_text(text)
    session.edited(path, "return value_0\n\ndef func_1(", "return value_1\n\ndef func_1(")
    path.write_text(text.replace("# step 7", "# step seven", 1))
    denied = session.ask(path)
    assert (denied is None) is formatter
    if denied:
        assert "step seven" in denied[2]


def test_line_endings_change_neither_the_diff_after_an_edit_nor_its_credit(session, tmp_path):
    answers = []
    for number, ending in enumerate(("\n", "\r\n")):
        folder = tmp_path / str(number)
        folder.mkdir()
        path = _python(folder / "billing.py")
        text = path.read_bytes().decode().replace("\r\n", "\n")

        def save(content):
            path.write_bytes(content.replace("\n", ending).encode())

        save(text)
        session.read(path)
        edited = text.replace("return value_0\n\ndef func_1(", "return value_1\n\ndef func_1(")
        save(edited)
        session.edited(path, "return value_0\n\ndef func_1(", "return value_1\n\ndef func_1(")
        save(edited.replace("# step 7", "# step seven", 1))
        denied = session.ask(path)
        assert denied and "2 lines changed (+1/-1)" in denied[2]
        answers.append((denied[2].replace(str(folder), ""), session.rc.credits[-1]))
    assert len(session.rc.credits) == 2 and answers[0] == answers[1]


def test_line_endings_alone_are_no_difference():
    assert delta_diff.compute_delta("a\nb\n", "a\r\nb\r\n") == (None, None)


def test_a_file_whose_line_endings_alone_changed_is_read_again_in_full(session, tmp_path):
    path = _python(tmp_path / "billing.py")
    text = path.read_bytes().replace(b"\r\n", b"\n")
    path.write_bytes(text)
    session.read(path)
    assert session.ask(path)  # control: unchanged, so it is answered from the cache
    path.write_bytes(text.replace(b"\n", b"\r\n"))
    assert session.ask(path) is None


@pytest.mark.parametrize("tool,args,before,after,explained", [
    ("Edit", {"old_string": "a", "new_string": "b"}, "a a\n", "b a\n", True),
    ("Edit", {"old_string": "a", "new_string": "b", "replace_all": True}, "a a\n", "b b\n", True),
    ("Edit", {"old_string": "a", "new_string": "b"}, "a a\n", "b  a\n", False),
    ("Edit", {"old_string": "x", "new_string": ""}, "x\ny\n", "y\n", True),
    ("Edit", {"old_string": "a\nb", "new_string": "c"}, "a\r\nb\r\n", "c\r\n", True),
    ("MultiEdit", {"edits": [{"old_string": "a", "new_string": "b"}, {"old_string": "b", "new_string": "c"}]}, "a\n", "c\n", True),
    ("Write", {"content": "new\n"}, "old\n", "new\n", True),
    ("Write", {"content": "new\n"}, "old\n", "new;\n", False),
    ("Edit", {}, "a\n", "b\n", False),
])
def test_only_the_edit_itself_explains_the_file(tool, args, before, after, explained):
    from read_evidence import edit_explains
    assert edit_explains({"tool_name": tool, "tool_input": args}, before, after) is explained


# R6 -----------------------------------------------------------------------

def test_a_cut_outline_says_how_much_is_missing():
    body = "".join(f"    def step_{i:02d}(self, a):\n" + "".join(f"        v{j} = a * {i * j}  # note {i}.{j}\n" for j in range(14)) + "        return a\n\n" for i in range(30))
    result = structure_map.summarize_python_source("class Billing:\n" + body, file_path="billing.py")
    shown = sum(f"step_{i:02d}" in result.replacement_text for i in range(30))
    assert 0 < shown < 30
    assert "(30)" in result.replacement_text or "(31)" in result.replacement_text
    assert " more" in result.replacement_text
