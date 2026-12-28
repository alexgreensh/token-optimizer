"""A dashboard build holds instruction texts and transcript records in a small form, with the same answers.

A background build is stopped at a memory limit, so what a build holds decides whether it ever finishes."""
import json
import random
import sys
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from _measure import cleanup_targets, instruction_reach, transcript_product  # noqa: E402

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


@pytest.fixture
def docs_of(tmp_path, monkeypatch):
    """dependencies() of a made-up profile whose other projects carry the given texts."""
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")  # a project of its own: its .claude is not the profile
    profile = tmp_path / ".claude"
    (profile / "skills/own-notes").mkdir(parents=True)
    (profile / "skills/own-notes/SKILL.md").write_text("---\nname: own-notes\n---\nown-notes\n", encoding="utf-8")
    facade = SimpleNamespace(CLAUDE_DIR=profile, SETTINGS_PATH=profile / "settings.json")

    def build(texts, part=1_000_000):
        monkeypatch.setattr(instruction_reach, "other_project_text", lambda *_a, **_k: list(texts))
        monkeypatch.setattr(cleanup_targets, "_PART_CHARS", part, raising=False)
        return cleanup_targets.dependencies(facade, {})
    return build


def _bytes(docs):
    return sum(map(sys.getsizeof, docs.values()))


def test_one_emoji_does_not_make_all_instructions_four_times_as_big(docs_of):
    line = "Run the deploy-check skill before you push anything to the main branch.\n"
    texts = [line * 400 for _ in range(50)]
    texts[7] += "Done \U0001F389 with caf\u00e9 \u2014 deploy-check\n"
    size = sum(map(len, texts))
    docs = docs_of(texts)
    assert _bytes(docs) < 1.03 * size  # only the line with the emoji may be wide
    assert cleanup_targets._referenced(docs, "deploy-check")


@pytest.mark.parametrize("name", ["alpha", "beta-two", "caf\u00e9", "\u8868\u8a08\u7b97", "own-notes", "Sales"])
@pytest.mark.parametrize("line", ["{}", "\U0001F389{}\U0001F389", "\u2014{}\u2014", "x{}", "{}-more", "caf\u00e9 {}.",
                                  "mcp__{}__run", "\U0001F389 mcp__{}__run", "\u017fale\u017f {}s", "a\r{}"])
def test_a_name_is_found_exactly_where_one_joined_text_has_it(docs_of, name, line):
    texts = ["first\nplain line", "before \u2014\n" + line.format(name) + "\nafter \U0001F389", "last"]
    docs, joined = docs_of(texts), {None: "\n".join(texts)}
    assert None in docs and all(isinstance(text, str) for text in docs.values())
    for mcp in (False, True):
        assert cleanup_targets._referenced(docs, name, mcp) == cleanup_targets._referenced(joined, name, mcp)
    assert not cleanup_targets._referenced(docs, "line before")  # lines of different texts never form a name


def test_random_texts_give_the_same_answers(docs_of):
    pick = random.Random(89)
    pieces = ["alpha", "beta", "-", " ", "\n", "_", "mcp__", "__", "\u00e9", "\u2014", "\U0001F680", "\r\n", ".", "ALPHA"]
    for _ in range(150):
        texts = ["".join(pick.choices(pieces, k=pick.randrange(1, 40))) for _ in range(pick.randrange(1, 6))]
        docs, joined = docs_of(texts, part=pick.choice((1, 20, 1_000_000))), {None: "\n".join(texts)}
        for name in ("alpha", "beta", "alpha-beta", "alphabeta", "\u00e9"):
            for mcp in (False, True):
                assert cleanup_targets._referenced(docs, name, mcp) == cleanup_targets._referenced(joined, name, mcp), texts


def test_a_skill_still_does_not_protect_itself(docs_of):
    docs = docs_of(["nothing here"])
    assert not cleanup_targets._referenced(docs, "own-notes")
    assert cleanup_targets._referenced(docs_of(["use own-notes \U0001F680"]), "own-notes")


PLACES = ["rules/style.md", "commands/ship.md", "agents/cfo.md", "hooks/check.py", "scripts/run.sh", "scripts/deep/er.py",
          "projects/-work/memory/notes.md", "skills/helper/tool.py", "skills/helper/deep/part.md"]


def _own_files(profile, text):
    for place in PLACES:
        path = profile / place
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.replace("NAME", "named-in-" + path.stem) + "helper\n" * ("helper" in place), encoding="utf-8")


def test_the_profiles_own_files_stay_small_too_and_every_name_is_found(docs_of, tmp_path):
    _own_files(tmp_path / ".claude", "Plain words about nothing in particular.\n" * 2000 + "Use NAME \U0001F389\nuse NAME\n")
    docs = docs_of([])
    assert _bytes(docs) < 1.03 * sum(map(len, docs.values()))
    for place in PLACES:
        for name in ("named-in-" + Path(place).stem, ("named-in-" + Path(place).stem).upper()):
            assert cleanup_targets._referenced(docs, name), place
            assert not cleanup_targets._referenced(docs, name[:-1]), place
    assert not cleanup_targets._referenced(docs, "helper")  # only its own files name it


def test_settings_and_claude_files_stay_one_text(docs_of, tmp_path):
    """The skill list looks up settings.json as a whole to leave our own entries out."""
    profile = tmp_path / ".claude"
    raw = '{\n  "note": "caf\u00e9 \U0001F389",\n  "skillOverrides": {"own-notes": "name-only"}\n}\n'
    (profile / "settings.json").write_text(raw, encoding="utf-8")
    (profile / "commands").mkdir()
    (profile / "commands/CLAUDE.md").write_text("Commands \U0001F389\nSee @more.md\n", encoding="utf-8")
    (profile / "commands/more.md").write_text("Imported line\n", encoding="utf-8")
    text = docs_of(["elsewhere"])[None]
    assert raw in text and "Commands \U0001F389\nSee @more.md\n\nImported line\n" in text
    assert "elsewhere" not in text


@pytest.mark.parametrize("place", PLACES)
def test_a_file_that_cannot_be_read_counts_as_not_looked(docs_of, tmp_path, monkeypatch, place):
    _own_files(tmp_path / ".claude", "Use NAME\n")
    docs_of([])
    facade = SimpleNamespace(CLAUDE_DIR=tmp_path / ".claude", SETTINGS_PATH=tmp_path / ".claude/settings.json")
    real, locked = Path.read_text, tmp_path / ".claude" / place

    def read(self, *args, **kwargs):
        if self == locked:
            raise PermissionError(13, "denied", str(self))
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read)
    with pytest.raises(PermissionError):
        cleanup_targets.dependencies(facade, {}, strict=True)
    docs = cleanup_targets.dependencies(facade, {})
    assert all(cleanup_targets._referenced(docs, "named-in-" + Path(p).stem) for p in PLACES if p != place)


def _transcript(path, calls):
    def row(i, **more):
        return json.dumps({"timestamp": (NOW - timedelta(minutes=i)).isoformat(), "cwd": "/work", **more}) + "\n"
    with path.open("w", encoding="utf-8") as out:
        out.write(row(9, type="attachment", attachment={"type": "skill_listing", "isInitial": True, "content": "x" * 900,
                                                        "skillCount": 12}))
        out.write(row(9, type="attachment", attachment={
            "type": "deferred_tools_delta", "addedNames": ["mcp__idle__x"], "addedLines": ["mcp__idle__x does things"]}))
        for i in range(calls):
            out.write(row(i % 600, type="assistant", message={"content": [
                {"type": "tool_use", "id": f"toolu_{path.stem}_{i}", "name": "mcp__busy__run", "input": {}}]}))
    return path


def test_the_second_question_reads_nothing_again_and_little_is_held(tmp_path, monkeypatch):
    paths = [_transcript(tmp_path / f"s{n}.jsonl", 1500) for n in range(12)]
    transcript_product._EVENTS.clear()
    reads, real = [], transcript_product._read_events
    monkeypatch.setattr(transcript_product, "_read_events", lambda source: reads.append(source) or real(source))
    transcript_product.scan(paths[:1], now=NOW)  # what the modules load once is not counted
    transcript_product._EVENTS.clear()
    tracemalloc.start()
    try:
        first = transcript_product.scan(paths, now=NOW)
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert transcript_product.scan(paths, now=NOW) == first and len(reads) == 1 + len(paths)
    assert first["listing"]["samples"] == 12 and [r["server"] for r in first["unused_connectors"]] == ["idle"]
    assert held / (12 * 1500) < 150, held  # bytes per call; as objects it was over 250
    transcript_product._EVENTS.clear()


def test_a_remembered_error_is_raised_again(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"timestamp": NOW.isoformat(), "attachment": {
        "type": "deferred_tools_delta", "addedLines": 7}}) + "\n", encoding="utf-8")
    transcript_product._EVENTS.clear()
    for _ in range(2):
        with pytest.raises(TypeError):
            transcript_product.scan([path], now=NOW)
    transcript_product._EVENTS.clear()
