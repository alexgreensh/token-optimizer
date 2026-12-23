"""The day a new model ships, the daily price refresh adds its card and releases by itself.

It did not: tests that named the newest model turned red with every new card, so the refresh
was refused every day. Here newer models of every family go into a copy of the repo, dearer than
today's, and the tests that read prices must stay green there. A wrong price for a model we
already know must still be refused.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

from helpers.planted_models import PRICES, REPO, add_newer_models, plant, write_everywhere

sys.path.insert(0, str(REPO / "scripts"))
import refresh_prices  # noqa: E402

GROUPS = {
    "prices": ["test_bundled_prices", "test_dated_prices", "test_price_alias_exact", "test_price_history",
               "test_price_patch", "test_price_ratios", "test_pricing_coverage", "test_openclaw_dist_prices",
               "test_effort_names"],
    "routing": ["test_routing_class_pricing", "test_savings_model_mix_reprice"],
    "own notes": ["test_own_price_card", "test_own_note_price"],
}


def copy_repo(target):
    """Every file of this checkout except the website, as a repo of its own that cannot reach the real one."""
    listed = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=REPO, check=True,
                            capture_output=True).stdout.decode().split("\0")
    for rel in listed:
        if rel and not rel.startswith("docs-site/") and (REPO / rel).is_file():
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / rel, target / rel)
    for step in (["init", "-q"], ["add", "-A"]):  # some tests ask git which files are tracked
        subprocess.run(["git", *step], cwd=target, check=True, capture_output=True)
    return target


@pytest.fixture(scope="module")
def planted(tmp_path_factory):
    repo = copy_repo(tmp_path_factory.mktemp("new_models") / "repo")
    return repo, plant(repo)


def run(repo, *tests):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TOKEN_OPTIMIZER_"))}
    return subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short", *tests],
                          cwd=repo, env=env, capture_output=True, text=True, timeout=600)


def test_the_plant_covers_every_family(planted):
    repo, names = planted
    for word in ("fable", "opus", "sonnet", "haiku", "gpt", "gemini"):
        assert any(word in name for name in names), word
    ask = ("import sys, json; sys.path.insert(0, 'skills/token-optimizer/scripts'); import measure as m; "
           "print(json.dumps([m._is_priced_model(n) for n in json.loads(sys.argv[1])]))")
    out = subprocess.run([sys.executable, "-B", "-c", ask, json.dumps(names)], cwd=repo, check=True,
                         capture_output=True, text=True).stdout
    assert json.loads(out) == [True] * len(names)


@pytest.mark.parametrize("group", GROUPS)
def test_newer_models_turn_no_test_red(planted, group):
    result = run(planted[0], *(f"tests/{name}.py" for name in GROUPS[group]))
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]


def test_newer_models_ship_without_a_human():
    old = json.loads((REPO / PRICES).read_text(encoding="utf-8"))
    new = json.loads(json.dumps(old))
    add_newer_models(new)
    assert not refresh_prices.validate(new)
    assert not refresh_prices.guard(old, new) + refresh_prices.history_alarms(old, new)


@pytest.mark.parametrize("model", ["opus_5_5", "sonnet_5", "haiku_4_5"])
def test_a_tripled_price_of_a_known_model_is_refused_twice(planted, model):
    repo, _ = planted
    good = json.loads((repo / PRICES).read_text(encoding="utf-8"))
    bad = json.loads(json.dumps(good))
    bad["anthropic"][model] = {field: rate * 3 for field, rate in good["anthropic"][model].items()}
    assert any(model in alarm for alarm in refresh_prices.guard(good, bad))
    write_everywhere(repo, bad)
    try:
        result = run(repo, "tests/test_bundled_prices.py::test_fallback_literals_equal_the_bundled_table")
    finally:
        write_everywhere(repo, good)
    assert result.returncode == 1 and "1 failed" in result.stdout and model in result.stdout, result.stdout[-3000:]
