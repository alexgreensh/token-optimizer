"""The switches on the page: clicks, refusals, unlock and the state after a reload (5.13.93)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/assets"
DOM = r"""
function node(data) { return {dataset: data || {}, style: {}, hidden: false, disabled: false, on: {}, attrs: {}, focused: 0,
  addEventListener: function(k, f) { this.on[k] = f; }, setAttribute: function(k, v) { this.attrs[k] = v; },
  removeAttribute: function(k) { delete this.attrs[k]; }, focus: function() { this.focused++; },
  classList: {add: function() {}, remove: function() {}}, closest: function() { return this.row; }}; }
var toast = node(); global.document = {getElementById: function() { return toast; }};
var esc = function(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;'); };
var sent = [], log = [], answer, live = true;
var have = {skills: {active: []}, mcp_servers: {active: [1]}};
var page = {lists: function(m) { return applyManageLists(have, m, 'claude'); }, manage: function(m) { log.push('list ' + m.n); }, live: function() { return live; }, fail: function(m) { log.push('fail: ' + m); },
  render: function(n) { log.push('render ' + (n || 'all')); }, terminal: function(c) { log.push('cmd ' + c); },
  post: function(path, body) { sent.push([path, body]);
    return answer instanceof Error ? Promise.reject(answer) : Promise.resolve({ok: answer.ok, json: function() { return Promise.resolve(answer); }}); }};
var features = {a: {enabled: false, source: 'default', label: 'A'}, b: {enabled: true, source: 'env', label: 'B',
  locked_by: {var: 'X_VAR', place: '~/.claude/settings.json', can_unlock: true}}};
var a = node({v5Name: 'a'}); a.row = node(); a.checked = false;
var open = node({switchUnlock: 'b'}), ask = node(), yes = node(), no = node(), box = node(); ask.hidden = true;
open.row = box; box.querySelector = function(q) { return q === '.switch-lock-ask' ? ask : /yes/.test(q) ? yes : no; };
bindFeatureSwitches({querySelectorAll: function(q) { return q === '[data-v5-name]' ? [a] : [open]; }}, features, page);
var wait = function() { return new Promise(function(r) { setTimeout(r, 5); }); };
function click(on) { a.checked = on; a.on.change(); }
(async function() { var out = {}; SCENE; console.log(JSON.stringify(out)); process.exit(0); })();
"""


def run(scene):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    code = [(ASSETS / name).read_text(encoding="utf-8") for name in ("feature_switches.js", "manage_switches.js")]
    script = "".join(code) + DOM.replace("SCENE", scene)
    ran = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


def test_a_saved_click_shows_the_answer_of_the_server():
    out = run("""answer = {ok: true, msg: 'A is on.', v5_features: {a: {enabled: true, source: 'config'}}};
      click(true); out.busy = a.disabled; await wait(); out.sent = sent; out.log = log; out.a = features.a; out.toast = toast.textContent;""")
    assert out["busy"] is True and out["sent"] == [["/api/v5/toggle", {"name": "a", "enabled": True}]]
    assert out["log"] == ["render a"] and out["toast"] == "A is on."
    assert out["a"] == {"enabled": True, "source": "config", "label": "A"}


@pytest.mark.parametrize("answer,said", [
    ("{ok: false, msg: 'Could not save A.'}", "Could not save A."),
    ("{ok: false, msg: ''}", "nothing changed"),
    ("new TypeError('Failed to fetch')", "did not answer"),
])
def test_a_click_that_was_not_saved_goes_back_and_says_why(answer, said):
    out = run("answer = %s; click(true); await wait(); out.log = log; out.back = [a.checked, a.disabled, a.row.style.opacity];" % answer)
    assert len(out["log"]) == 1 and said in out["log"][0]
    assert out["back"] == [False, False, "1"]


def test_a_page_without_a_server_gives_the_command():
    out = run("live = false; click(true); yes.on.click(); await wait(); out.log = log; out.sent = sent; out.checked = a.checked;")
    assert out == {"log": ["cmd v5 enable a", "cmd v5 enable b --unlock"], "sent": [], "checked": False}


def test_unlocking_asks_first_and_keeps_the_feature_as_it_is():
    out = run("""answer = {ok: true, msg: 'ok', v5_features: {b: {enabled: true, source: 'config'}}};
      open.on.click(); await wait(); out.asked = [ask.hidden, sent.length]; no.on.click(); out.left = [ask.hidden, sent.length];
      open.on.click(); yes.on.click(); await wait(); out.sent = sent; out.b = features.b;""")
    assert out["asked"] == [False, 0] and out["left"] == [True, 0]
    assert out["sent"] == [["/api/v5/toggle", {"name": "b", "enabled": True, "unlock": True}]]
    assert "locked_by" not in out["b"] and out["b"]["source"] == "config"


def test_a_locked_switch_names_the_line_and_offers_a_way_out():
    out = run("""out.can = lockedSwitchHtml('b', features.b, esc); features.b.locked_by.can_unlock = false; features.b.locked_by.in_file = true;
      out.cannot = lockedSwitchHtml('b', features.b, esc); out.none = lockedSwitchHtml('a', features.a, esc);
      features.b.locked_by.var = '<img>'; out.odd = lockedSwitchHtml('b', features.b, esc);""")
    assert "X_VAR" in out["can"] and "data-switch-unlock=" in out["can"] and "settings.json" in out["can"]
    assert "data-switch-unlock" not in out["cannot"] and "Remove that line" in out["cannot"]
    assert out["none"] == "" and "<img>" not in out["odd"]


def test_an_older_page_learns_what_is_saved_now():
    out = run("""answer = {ok: true, v5_features: {a: {enabled: true, source: 'config'}, z: {enabled: true}}};
      await refreshFeatureSwitches(features, page); await refreshFeatureSwitches(features, page);
      answer = {ok: false}; await refreshFeatureSwitches(features, page); answer = new Error('x'); await refreshFeatureSwitches(features, page);
      out.log = log; out.a = features.a.enabled; out.z = 'z' in features; out.path = sent[0][0];""")
    assert out == {"log": ["render all"], "a": True, "z": False, "path": "/api/v5/states"}


def test_an_answer_older_than_the_last_click_is_ignored():
    out = run("""var late; page.post = function(path) { return path === '/api/v5/states'
        ? new Promise(function(r) { late = r; }) : Promise.resolve({json: function() { return {ok: true, v5_features: {a: {enabled: true}}}; }}); };
      var asked = refreshFeatureSwitches(features, page); click(true); await wait();
      late({ok: true, json: function() { return {ok: true, v5_features: {a: {enabled: false}}}; }}); await asked; out.a = features.a.enabled;""")
    assert out["a"] is True


def test_clicks_that_overlap_end_with_the_saved_states():
    out = run("""page.refresh = function() { log.push('refresh ' + features.a.enabled); }; var held = [];
      page.post = function() { return new Promise(function(r) { held.push(function(v) { r({json: function() { return v; }}); }); }); };
      var sk = node({manageType: 'skill-off', manageName: 's'}); sk.row = node();
      sendManageSwitch(sk, new Set(), 'Claude', page); click(true); await wait();
      held[0]({ok: true, manage: {n: 1}}); await wait(); out.early = log.slice();
      held[1]({ok: true, v5_features: {a: {enabled: true}}}); await wait(); out.log = log.slice(1);
      a.disabled = false; click(false); await wait(); held[2]({ok: true, v5_features: {a: {enabled: false}}}); await wait(); out.alone = log.slice(3);""")
    assert out == {"early": ["list 1"], "log": ["render a", "refresh true"], "alone": ["render a"]}


def test_skill_and_server_lists_are_refreshed_too():
    out = run("""answer = {ok: true, v5_features: {}, manage: {skills: {active: []}, mcp_servers: {active: []}}};
      await refreshFeatureSwitches(features, page); out.have = have; out.log = log;
      out.codex = applyManageLists({skills: 1, mcp_servers: 2}, {skills: 3, mcp_servers: 2}, 'codex');""")
    assert out == {"have": {"skills": {"active": []}, "mcp_servers": {"active": []}}, "log": ["render all"], "codex": False}


MANAGE = """var sk = node({manageType: 'skill-off', manageName: 's'}); sk.row = node(); sk.checked = false; var changes = new Set();
  var go = async function(type) { sk.dataset.manageType = type; sk.disabled = false; sendManageSwitch(sk, changes, 'Claude', page);
    sendManageSwitch(sk, changes, 'Claude', page); await wait(); return toast.textContent; };"""


def test_a_skill_switch_sends_once_and_names_the_restart_only_when_needed():
    out = run(MANAGE + """answer = {ok: true, manage: {n: 1}}; out.off = await go('skill-off'); out.sent = sent.length;
      out.back = await go('skill-on'); out.earlier = await go('skill-on'); out.left = changes.size; out.path = sent[0][0];""")
    assert out["sent"] == 1 and out["path"] == "/api/skill/archive"
    assert out["off"] == "Turned off. Restart Claude to apply."
    assert out["back"] == "Back to how it was. No restart needed."
    assert out["earlier"] == "Turned on. Restart Claude to apply." and out["left"] == 1


@pytest.mark.parametrize("answer,said", [("{ok: false, message: 'Failed to archive: s'}", "Failed to archive: s"),
                                         ("new SyntaxError('Unexpected token')", "did not answer")])
def test_a_skill_switch_that_failed_goes_back(answer, said):
    out = run(MANAGE + "answer = %s; await go('skill-off'); out.log = log; out.back = [sk.checked, sk.disabled]; out.left = changes.size;" % answer)
    assert said in out["log"][0] and out["back"] == [True, False] and out["left"] == 0


def test_the_overview_counts_only_what_saves():
    out = run("""var f = {m: {label: 'M', recommended: true, impact_pct: 0}, d: {label: 'D', recommended: true, impact_pct: 20},
        keepwarm: {label: 'K'}, e: {label: 'E', source: 'env', impact_pct: 9}};
      var r = switchRecommendation(f); out.first = [r.total_disabled_impact_pct, r.recommendation, r.disabled_features.length];
      f.d.enabled = true; r = switchRecommendation(f); out.then = [r.has_savings_available, r.disabled_features.length];""")
    assert out["first"] == [20, "Turn on 1 more recommended feature to save up to 20% more tokens per session", 3]
    assert out["then"] == [False, 2]


def test_rows_open_with_the_keyboard():
    out = run("""var key, row = {hasAttribute: function() { return true; }, click: function() { log.push('open'); }}, stop = function() { log.push('kept'); };
      bindRowKeys({addEventListener: function(k, f) { key = f; }});
      key({key: 'Enter', target: row, preventDefault: stop}); key({key: 'a', target: row, preventDefault: stop});
      key({key: ' ', target: {hasAttribute: function() { return false; }}, preventDefault: stop}); out.log = log;""")
    assert out["log"] == ["kept", "open"]


def test_the_page_uses_the_module():
    page = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    for piece in ("/*@include feature_switches.js*/", "bindFeatureSwitches(el, v5Features, switchPage)",
                  "lockedSwitchHtml(fname, f, esc)", "refreshFeatureSwitches(saved, window.__TOKEN_SWITCH_PAGE)",
                  "window.__TOKEN_API_POST(path, body, true)", "/*@include manage_switches.js*/",
                  "sendManageSwitch(e.target, window._managePending", "bindRowKeys(document)",
                  "now.v5_features = data.manage.v5_features;", "refreshFeatureSwitches(data.manage && data.manage.v5_features, switchPage)"):
        assert page.count(piece) == 1, piece
    assert page.count('<a class="nav-item') == 11 and page.count('aria-current="page"') == 1
    assert page.count(" data-opens") >= 4
