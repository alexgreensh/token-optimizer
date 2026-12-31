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
var page = {live: function() { return live; }, fail: function(m) { log.push('fail: ' + m); },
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
    script = (ASSETS / "feature_switches.js").read_text(encoding="utf-8") + DOM.replace("SCENE", scene)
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
    out = run("""out.can = lockedSwitchHtml('b', features.b, esc); features.b.locked_by.can_unlock = false;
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


def test_the_page_uses_the_module():
    page = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    for piece in ("/*@include feature_switches.js*/", "bindFeatureSwitches(el, v5Features, switchPage)",
                  "lockedSwitchHtml(fname, f, esc)", "refreshFeatureSwitches(saved, window.__TOKEN_SWITCH_PAGE)",
                  "window.__TOKEN_API_POST(path, body, true)"):
        assert page.count(piece) == 1, piece
