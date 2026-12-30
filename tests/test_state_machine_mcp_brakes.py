import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))

from detectors import cache_instability


def test_malformed_server_baseline_reseeds_on_measure(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cache_instability, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(cache_instability, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(cache_instability, "_MCP_SCAN_CACHE", {})
    monkeypatch.setattr(cache_instability, "_PROCESS_SCAN_CACHE", {})
    path = tmp_path / "cache_instability_mcp_state.json"
    key = str(tmp_path.resolve())
    path.write_text(json.dumps({key: {"servers": [{}]}}), encoding="utf-8")

    assert cache_instability.detect_cache_instability({}) == []
    assert json.loads(path.read_text(encoding="utf-8"))[key]["servers"] == []
