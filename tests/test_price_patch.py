"""The privileged publish job applies only the patch the price build produced,
and only when it touches exactly the price tables and their mirrors."""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "price_patch.py"
PRICES = "skills/token-optimizer/pricing/prices.json"
OTHER = "scripts/tool.py"
COPIES = [PRICES, "plugins/token-optimizer/" + PRICES, "cowork/token-optimizer/" + PRICES]
TS = ["openclaw/src/prices.generated.ts", "opencode/src/prices.generated.ts"]
DIST_JS = "openclaw/dist/prices.generated.js"
sys.path.insert(0, str(REPO / "scripts"))
import refresh_prices  # noqa: E402


def git(repo, *args, **kw):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, **kw).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    for rel in (*COPIES, *TS, OTHER, DIST_JS, "CHANGELOG.md", "package.json", "skills/token-optimizer/scripts/measure.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        if rel in COPIES + TS:
            (root / rel).write_bytes((REPO / rel).read_bytes())
        else:
            (root / rel).write_text("old\n" * 20)
    git(tmp_path, "init", "-q", str(root))
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "t")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


def make_patch(repo, change):
    """Pack the change exactly as the refresh job does, then put the tree back."""
    change()
    git(repo, "add", "-A")
    patch = repo.parent / "prices.patch"
    # -M so a rename is spelled as a rename in the patch, the harder case.
    patch.write_bytes(subprocess.run(["git", "diff", "--cached", "--binary", "-M"], cwd=repo, check=True,
                                     capture_output=True).stdout)
    git(repo, "reset", "-q", "--hard")
    git(repo, "clean", "-qfd")
    return patch


def check(repo, patch, sha=None, command="check"):
    sha = hashlib.sha256(patch.read_bytes()).hexdigest() if sha is None else sha
    return subprocess.run([sys.executable, str(SCRIPT), command, "--sha256", sha, str(patch)],
                          cwd=repo, capture_output=True, text=True)


def rejected(repo, patch, **kw):
    before = git(repo, "status", "--porcelain"), git(repo, "ls-files", "-s")
    res = check(repo, patch, **kw)
    assert res.returncode != 0, res.stdout
    assert (git(repo, "status", "--porcelain"), git(repo, "ls-files", "-s")) == before
    return res.stderr


def edit(repo, rel, text="new\n"):
    return lambda: (repo / rel).write_text(text)


def put(path, text):
    path.write_bytes(text.encode("utf-8"))  # exact bytes, also on Windows


def prices(repo, mutate=None):
    """A complete, honest price change (or one bent by `mutate`): three copies, both rendered tables."""
    def change():
        doc = json.loads((repo / PRICES).read_text(encoding="utf-8"))
        doc["openai"]["gpt-5.4"]["input"] = 2.75
        if mutate:
            mutate(doc)
        for rel in COPIES:
            put(repo / rel, json.dumps(doc, indent=1) + "\n")
        for rel in TS:
            put(repo / rel, refresh_prices.render_ts(doc))
    return change


def test_price_files_pass_and_nothing_is_applied(repo):
    patch = make_patch(repo, prices(repo))
    res = check(repo, patch)
    assert res.returncode == 0, res.stderr
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("command", ["verify", "check"])
def test_tampered_patch_is_refused(repo, command):
    patch = make_patch(repo, prices(repo))
    sha = hashlib.sha256(patch.read_bytes()).hexdigest()
    patch.write_bytes(patch.read_bytes().replace(b"2.75", b"2.76"))
    assert sha != hashlib.sha256(patch.read_bytes()).hexdigest()
    assert "sha256" in rejected(repo, patch, sha=sha, command=command)


@pytest.mark.parametrize("command", ["verify", "check"])
@pytest.mark.parametrize("sha", ["", "0", "x" * 64])
def test_a_missing_or_malformed_hash_is_refused(repo, sha, command):
    assert "sha256" in rejected(repo, make_patch(repo, edit(repo, PRICES)), sha=sha, command=command)


def rename(repo):
    git(repo, "mv", PRICES, "skills/token-optimizer/pricing/moved.json")


def rename_onto(repo):
    (repo / PRICES).unlink()
    git(repo, "mv", "-f", OTHER, PRICES)


def symlink(repo):
    (repo / PRICES).unlink()
    (repo / PRICES).symlink_to("../../../scripts/tool.py")


@pytest.mark.parametrize("change", [
    lambda r: (prices(r)(), edit(r, OTHER)()),
    lambda r: (prices(r)(), (r / ".github/workflows").mkdir(parents=True), edit(r, ".github/workflows/x.yml")()),
    lambda r: (prices(r)(), edit(r, PRICES + ".extra")()),
    rename, rename_onto,
    pytest.param(symlink, marks=pytest.mark.skipif(os.name == "nt", reason="symlinks need rights on Windows")),
    lambda r: (r / PRICES).unlink(),
    pytest.param(lambda r: (r / PRICES).chmod(0o755), marks=pytest.mark.skipif(os.name == "nt", reason="no mode bits")),
], ids=["extra-path", "workflow", "new-file", "rename", "rename-onto", "symlink", "delete", "mode"])
def test_anything_but_an_edit_of_a_price_file_is_refused(repo, change):
    assert "refused" in rejected(repo, make_patch(repo, lambda: change(repo)))


def test_empty_and_unappliable_patches_are_refused(repo):
    patch = repo.parent / "prices.patch"
    patch.write_text("")
    rejected(repo, patch)
    patch = make_patch(repo, edit(repo, PRICES))
    edit(repo, PRICES, "moved on\n")()
    git(repo, "commit", "-qam", "main moved")
    rejected(repo, patch)


def test_allowlist_is_exactly_the_tracked_price_files():
    sys.path.insert(0, str(REPO / "scripts"))
    import price_patch
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    tracked = git(REPO, "ls-files").split()
    assert price_patch.ALLOWED == {f for f in tracked if re.search(
        r"(^|/)pricing/prices\.json$|(^|/)prices\.generated\.(js|ts|d\.ts)(\.map)?$", f)}


def test_every_job_that_applies_the_patch_verifies_it_first():
    text = (REPO / ".github" / "workflows" / "refresh-prices.yml").read_text(encoding="utf-8")
    assert "patch_sha256: ${{ steps.pack.outputs.patch_sha256 }}" in text
    applies = [m.start() for m in re.finditer(r"git apply", text)]
    assert len(applies) == 4  # dist, pytest, native, publish
    # `--` ends the options, so no path can be read as one.
    assert text.count('git apply --index -- "$RUNNER_TEMP/change/prices.patch"') == 4
    assert "price_patch.py verify" not in text
    for command, at in zip(("check",) * 4, applies):
        step = text[text.rindex("      - name:", 0, at):at]
        assert "PATCH_SHA256: ${{ needs.refresh.outputs.patch_sha256 }}" in step
        run = step[step.index("set -euo pipefail"):]
        assert f'python3 -I scripts/price_patch.py {command} --sha256 "$PATCH_SHA256"' in run


def append(rel, text):
    return lambda r: put(r / rel, (r / rel).read_text(encoding="utf-8") + text)


@pytest.mark.parametrize("bend,why", [
    (append(TS[0], "fetch('https://example.invalid');\n"), "openclaw/src/prices.generated.ts"),
    (append(TS[1], "\n"), "opencode/src/prices.generated.ts"),
    (append(COPIES[1], "\n"), "differ"),
    (append(COPIES[2], " "), "differ"),
], ids=["code-in-openclaw-ts", "blank-line-in-opencode-ts", "plugins-copy", "cowork-copy"])
def test_files_that_are_not_rendered_from_the_prices_are_refused(repo, bend, why):
    assert why in rejected(repo, make_patch(repo, lambda: (prices(repo)(), bend(repo))))


EVIL = "0 / 1e6 }, }; globalThis.x = 1; //"


def _dated(doc):
    doc["dated"]["gemini-4-argon"][0]["card"]["input"] = EVIL


def _dated_date(doc):
    doc["dated"]["gemini-4-argon"][0]["before"] = "2027-12-01"


@pytest.mark.parametrize("mutate", [
    lambda d: d["openai"]["gpt-5.4"].update(input=EVIL),
    lambda d: d["openai"]["gpt-5.4"].update(cache_write_1h=EVIL),
    lambda d: d["openai"]["gpt-5.4"].update(output=True),
    lambda d: d["gemini"].update({'x"]; evil(); //': {"input": 1.0, "output": 1.0}}),
    lambda d: d["openai_long_context"].update({"gpt-5.4\n": {"input": 1.0, "output": 1.0}}),
    lambda d: d["gemini"].clear(),
    _dated, _dated_date,
    lambda d: d.update(dated={}),
], ids=["code-as-rate", "code-as-1h-rate", "bool-rate", "code-as-key", "newline-key", "gutted", "code-as-dated-rate", "dated-day", "dated-gone"])
def test_prices_that_render_to_code_are_refused_even_when_everything_matches(repo, mutate):
    """The .ts here IS the render of the prices, so only checking the values can refuse it."""
    assert "refused" in rejected(repo, make_patch(repo, prices(repo, mutate)))


def test_unreadable_prices_are_refused(repo):
    patch = make_patch(repo, lambda: [put(repo / rel, "[1, 2") for rel in COPIES])
    assert "refused" in rejected(repo, patch)
    patch = make_patch(repo, lambda: [put(repo / rel, "[]") for rel in COPIES])
    assert "refused" in rejected(repo, patch)


def test_prices_without_their_rendered_tables_are_refused(repo):
    def only_json():
        prices(repo)()
        for rel in TS:
            put(repo / rel, git(repo, "show", "HEAD:" + rel))
    assert "prices.generated.ts" in rejected(repo, make_patch(repo, only_json))


def dist_hash(repo):
    git(repo, "add", "-A")
    res = subprocess.run([sys.executable, "-I", str(SCRIPT), "dist-hash"], cwd=repo, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def staged(repo, kind, sha=None):
    """By default the rebuild agrees with whatever dist is staged, so only the path rule is under test."""
    git(repo, "add", "-A")
    if sha is None:
        sha = dist_hash(repo) if git(repo, "ls-files", "openclaw/dist") else "0" * 64
    return subprocess.run([sys.executable, "-I", str(SCRIPT), f"staged-{kind}", "--sha256", sha],
                          cwd=repo, capture_output=True, text=True)


def test_staged_release_files_pass(repo):
    prices(repo)()
    edit(repo, "CHANGELOG.md")()
    edit(repo, "package.json")()
    assert staged(repo, "release").returncode == 0


@pytest.mark.parametrize("kind", ["release", "review"])
@pytest.mark.parametrize("plant", [
    lambda r: edit(r, "skills/planted.py")(),
    lambda r: edit(r, "skills/token-optimizer/scripts/measure.py")(),
    lambda r: edit(r, "skills/token-optimizer/pricing/extra.json")(),
    lambda r: edit(r, "openclaw/dist/planted.js")(),
    lambda r: edit(r, OTHER)(),
    lambda r: (r / DIST_JS).unlink(),
    lambda r: git(r, "mv", OTHER, "skills/moved.py"),
    pytest.param(lambda r: (r / TS[0]).chmod(0o755), marks=pytest.mark.skipif(os.name == "nt", reason="no mode bits")),
    pytest.param(lambda r: ((r / DIST_JS).unlink(), (r / DIST_JS).symlink_to("../../" + OTHER)),
                 marks=pytest.mark.skipif(os.name == "nt", reason="symlinks need rights on Windows")),
], ids=["new-under-skills", "edit-under-skills", "new-in-pricing", "new-in-dist", "script", "delete", "rename", "mode", "symlink"])
def test_staged_anything_else_is_refused(repo, kind, plant):
    prices(repo)()
    plant(repo)
    res = staged(repo, kind)
    assert res.returncode != 0 and "refused" in res.stderr


def test_a_review_pr_carries_prices_only(repo):
    prices(repo)()
    assert staged(repo, "review").returncode == 0
    edit(repo, "CHANGELOG.md")()
    assert staged(repo, "review").returncode != 0


def test_nothing_staged_is_refused(repo):
    assert staged(repo, "release").returncode != 0


def test_release_allowlist_names_tracked_files_only():
    import price_patch
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    assert price_patch.RELEASE <= set(git(REPO, "ls-files").split())
    assert price_patch.ALLOWED < price_patch.RELEASE


def test_both_commits_in_publish_are_gated_by_the_committed_script():
    text = (REPO / ".github" / "workflows" / "refresh-prices.yml").read_text(encoding="utf-8")
    publish = text[text.index("\n  publish:"):]
    parts = publish.split("          git add -A\n")
    assert len(parts) == 3 and publish.count("git commit") == 2
    for kind, sha, tail in (("release", "DIST_RELEASE_SHA256", parts[1]), ("review", "DIST_SHA256", parts[2])):
        # The very next command, from HEAD rather than the tree the tests and the bump ran in.
        assert tail.startswith(f"          git show HEAD:scripts/price_patch.py | python3 -I - staged-{kind} --sha256 \"${sha}\"\n          git commit")


@pytest.mark.parametrize("kind", ["release", "review"])
def test_a_compiled_file_the_rebuild_did_not_produce_is_refused(repo, kind):
    prices(repo)()
    rebuilt = dist_hash(repo)
    assert staged(repo, kind, rebuilt).returncode == 0
    with open(repo / DIST_JS, "a", encoding="utf-8") as fh:
        fh.write("require('child_process');\n")  # an allowed path, a plain edit
    res = staged(repo, kind, rebuilt)
    assert res.returncode != 0 and "rebuild" in res.stderr


@pytest.mark.parametrize("kind", ["release", "review"])
@pytest.mark.parametrize("sha", ["", "0", "x" * 64])
def test_no_hash_from_the_rebuild_is_a_refusal(repo, kind, sha):
    prices(repo)()
    assert staged(repo, kind, sha).returncode != 0


def test_the_dist_hash_covers_names_modes_and_bytes(repo):
    seen = {dist_hash(repo)}
    path = repo / DIST_JS
    original = path.read_bytes()
    path.write_bytes(original + b"\n")
    seen.add(dist_hash(repo))
    path.write_bytes(original.replace(b"\n", b"\r\n") if b"\n" in original else original + b"\r\n")
    seen.add(dist_hash(repo))
    path.write_bytes(original)
    (repo / "openclaw/dist/extra.js").write_text("x\n")
    seen.add(dist_hash(repo))
    (repo / "openclaw/dist/extra.js").rename(repo / "openclaw/dist/other.js")
    seen.add(dist_hash(repo))
    (repo / "openclaw/dist/other.js").unlink()
    if os.name != "nt":
        path.chmod(0o755)
        seen.add(dist_hash(repo))
        path.chmod(0o644)
        assert len(seen) == 6
    assert len(seen) >= 5
    edit(repo, OTHER)()
    assert dist_hash(repo) in seen  # nothing outside openclaw/dist


def test_dist_is_rebuilt_by_a_job_that_cannot_write():
    text = (REPO / ".github" / "workflows" / "refresh-prices.yml").read_text(encoding="utf-8")
    job = text[text.index("\n  dist:\n"):text.index("\n  pytest:\n")]
    assert "permissions" not in job and "secrets." not in job and "github.token" not in job  # the workflow default: contents read
    assert "persist-credentials: false" in job
    clean, build = job.index("rm -rf openclaw/dist"), job.index("npm run build")
    assert job.index("price_patch.py check") < job.index("git apply") < clean < build < job.index("bump_patch_version.py")
    assert job.count("git show HEAD:scripts/price_patch.py | python3 -I - dist-hash") == 2 and job.count("npm run build") == 2
    publish = text[text.index("\n  publish:"):]
    for env, out in (("DIST_SHA256", "dist_sha256"), ("DIST_RELEASE_SHA256", "dist_release_sha256")):
        assert f"{env}: ${{{{ needs.dist.outputs.{out} }}}}" in publish


def decided(repo, patch):
    res = check(repo, patch, command="decide")
    assert res.returncode == 0, res.stderr
    assert git(repo, "status", "--porcelain") == ""  # nothing applied
    return res.stdout.strip(), res.stderr


def add_model(doc):
    doc["openai"]["gpt-test-new"] = {"input": 1.0, "output": 2.0, "cache_read": 0.1}


def triple(doc):
    doc["openai"]["gpt-5.4"]["input"] = doc["openai"]["gpt-5.4"]["input"] * 3


def test_publish_recomputes_release_or_review_from_the_trusted_base(repo):
    # A new model reprices nothing: it may ship. Any rate change of a shipped
    # card would reprice past usage, and threefold trips the 2x guard too:
    # review, whatever the fetch job's exit code said.
    def only_new(doc):
        add_model(doc)
        doc["openai"]["gpt-5.4"]["input"] = json.loads((repo / PRICES).read_text())["openai"]["gpt-5.4"]["input"]
    assert decided(repo, make_patch(repo, prices(repo, only_new)))[0] == "10"
    code, why = decided(repo, make_patch(repo, prices(repo)))
    assert code == "3" and "openai.gpt-5.4: current card changed" in why
    code, why = decided(repo, make_patch(repo, prices(repo, triple)))
    assert code == "3" and "openai.gpt-5.4.input" in why


def test_decide_refuses_a_patch_that_fails_the_check(repo):
    patch = make_patch(repo, lambda: (prices(repo)(), append(TS[0], "x\n")(repo)))
    assert "openclaw/src/prices.generated.ts" in rejected(repo, patch, command="decide")


def test_publish_routes_on_its_own_decision_not_the_fetch_job_code():
    text = (REPO / ".github" / "workflows" / "refresh-prices.yml").read_text(encoding="utf-8")
    publish = text[text.index("\n  publish:"):]
    apply = publish[publish.index("- name: Apply the tested change"):publish.index("- name: Release the new prices")]
    assert "id: apply" in apply
    decide = 'decision=$(python3 -I scripts/price_patch.py decide --sha256 "$PATCH_SHA256" "$RUNNER_TEMP/change/prices.patch")'
    assert apply.index("price_patch.py check") < apply.index(decide) < apply.index("git apply --index")
    assert 'if [ "$CODE" != "10" ]; then decision=3; fi' in apply  # it can only get stricter
    release = publish[publish.index("- name: Release the new prices"):]
    assert release.splitlines()[1].strip() == "if: steps.apply.outputs.code == '10' && env.TESTS_OK == 'true'"
    review = publish[publish.index("- name: Open a review PR instead"):]
    assert review.splitlines()[1].strip() == (
        "if: steps.apply.outputs.code == '3' || (steps.apply.outputs.code == '10' && env.TESTS_OK != 'true')")
