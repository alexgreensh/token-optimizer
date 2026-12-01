"""What the READMEs promise about savings."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
READMES = ("README.md", "README.ja.md", "README.ko.md", "README.zh-CN.md")
OVERCLAIMS = ("every%20session", "real dollars every session", "Every saving is cache-safe and measured",
              "すべての節約はキャッシュセーフで測定されます", "모든 절감은 캐시에 안전하고 측정됩니다",
              "每一项节省都对缓存安全且经过测量")
SCOPE = {"README.md": ("eligible sessions", "API-equivalent", "estimate"),
         "README.ja.md": ("対象となるセッション", "API換算", "推定"),
         "README.ko.md": ("대상 세션", "API 환산", "추정"),
         "README.zh-CN.md": ("符合条件的会话", "API 等值", "估算")}


@pytest.mark.parametrize("name", READMES)
def test_readme_does_not_promise_measured_dollars_for_every_session(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    assert [c for c in OVERCLAIMS if c in text] == []


@pytest.mark.parametrize("name", READMES)
def test_readme_says_what_a_saving_covers(name):
    paragraph = next(line for line in (ROOT / name).read_text(encoding="utf-8").splitlines()
                     if line.startswith("**") and "Headroom" in line)
    assert [w for w in SCOPE[name] if w not in paragraph] == []
