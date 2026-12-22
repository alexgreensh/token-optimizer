"""An unattended fork must be worth its entire request before it starts."""
import json

import pytest

from test_keepwarm_auto import auto, decide, m, policy, ready_install


def test_warmup_prices_the_reply_before_deciding(policy):
    def cost(model, fresh, output, read, write, **kwargs):
        return 10.0 if write else 1.0 + output * 0.001

    policy._get_model_cost = cost
    decision = decide(policy)
    assert decision["action"] == "stop" and decision["reason"] == "not-worth-it"
    # The bare read costs 1.0 and would clear the margin. The priced reply tips it.
    expected = decision["p_return"] * decision["avoided_usd"]
    assert auto.MARGIN * 1.0 <= expected < auto.MARGIN * decision["ping_cost_usd"]


@pytest.mark.parametrize("source", ["project", "global", "scoped", "malformed"])
def test_headless_fork_skips_incompatible_mcp_before_spend(m, monkeypatch, source):
    facade, now, record = ready_install(m, monkeypatch)
    project = m[1]
    path = project / ".mcp.json"
    settings = {"mcpServers": {"lab": {"command": "fixture"}}}
    if source in ("global", "scoped"):
        path = facade._keepwarm_default_claude_json_path()
    if source == "scoped":
        settings = {"projects": {str(project): settings}}
    path.write_text("{" if source == "malformed" else json.dumps(settings))
    calls = []
    tick = facade.keepwarm_tick(now=now, runner=lambda *args: calls.append(args))
    assert tick["decisions"] == [{"session_id": record["session_id"], "action": "stop",
                                  "reason": "incompatible-prefix"}]
    assert not calls and not facade._keepwarm_load_ledger_rows()
