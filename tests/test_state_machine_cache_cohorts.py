import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))

import cache_ttl_cohorts as cohorts
import cache_ttl_launch as launches


def test_malformed_cohort_state_defaults_to_one_hour(tmp_path):
    path = cohorts.state_path(tmp_path)
    path.parent.mkdir()
    state = cohorts._empty_state()
    state["cohorts"][cohorts.COHORT_INTERACTIVE]["state"] = []
    path.write_text(json.dumps(state), encoding="utf-8")

    result = cohorts.decide_prestart_ttl(
        snapshot_dir=tmp_path, cohort=cohorts.COHORT_INTERACTIVE,
        controls={"settings_state": "ok"},
        env={cohorts.ENV_KILL_SWITCH: "1"},
    )

    assert result["recommended_ttl"] == "1h"
    assert result["reason"].startswith("state_fail_closed:")


def test_oversize_cohort_state_closes_read_descriptor(monkeypatch, tmp_path):
    path = cohorts.state_path(tmp_path)
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cohorts, "STATE_FILE_CAP_BYTES", 1)
    assert_closed_on_rejection(monkeypatch, cohorts.load_state, tmp_path)


def assert_closed_on_rejection(monkeypatch, load, tmp_path):
    opened = []
    real_open = os.open

    def track_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", track_open)
    assert load(tmp_path) == (None, "corrupt")
    assert len(opened) == 1
    try:
        os.fstat(opened[0])
    except OSError:
        return
    os.close(opened[0])
    raise AssertionError("oversized state leaked its read descriptor")



def test_malformed_launch_receipt_cannot_prove_attribution(tmp_path):
    path = launches.launches_path(tmp_path)
    path.parent.mkdir()
    store = launches._empty_store()
    store["launches"]["launch"] = {"state": []}
    store["session_index"]["session"] = "launch"
    path.write_text(json.dumps(store), encoding="utf-8")

    assert launches.get_applied_launch_for_session(tmp_path, "session") is None


def test_oversize_launch_store_closes_read_descriptor(monkeypatch, tmp_path):
    path = launches.launches_path(tmp_path)
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(launches, "LAUNCH_FILE_CAP_BYTES", 1)

    assert_closed_on_rejection(monkeypatch, launches.load_launches, tmp_path)
