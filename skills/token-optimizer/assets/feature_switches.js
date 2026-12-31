/* ========== FEATURE SWITCHES (assets/feature_switches.js) ==========
 * The on/off switches on the Manage tab: what a locked one says, what a click
 * does, and how the page learns the state saved since it was built.
 * Inlined into dashboard.html by scripts/dashboard_assets.py.
 */
function switchFailure(resp) {
  return (resp && (resp.msg || resp.message || resp.error)) ||
    'That did not work and nothing changed. Reload the page and try again.';
}

var SWITCH_NO_ANSWER = 'The dashboard server did not answer, so nothing was confirmed. Reload the page to see the saved state.';
var switchClicks = 0; // a state asked for before the last click is out of date

// The JSON answer, or one plain sentence when there is none.
function switchReply(sent) {
  return sent.then(function(r) { return r.json(); }).catch(function(err) {
    throw err instanceof TypeError || err instanceof SyntaxError ? new Error(SWITCH_NO_ANSWER) : err;
  });
}

// Answers of clicks that overlap can hold states from before the other one was saved,
// so the page asks once more when the last of them is done.
var switchBusy = 0, switchOverlap = false;
function sendSwitch(page, path, body) {
  switchClicks++;
  if (switchBusy++) switchOverlap = true;
  return switchReply(page.post(path, body)).finally(function() {
    if (--switchBusy || !switchOverlap) return;
    switchOverlap = false;
    setTimeout(page.refresh, 0);
  });
}

function switchToast(text) {
  var toast = document.getElementById('hook-toast');
  if (!toast) {
    toast = document.createElement('div');
    toast.id = 'hook-toast';
    toast.className = 'hook-cmd-toast';
    toast.setAttribute('role', 'status');
    document.body.appendChild(toast);
  }
  toast.textContent = text;
  toast.classList.add('visible');
  clearTimeout(toast._hide);
  toast._hide = setTimeout(function() { toast.classList.remove('visible'); }, 4000);
}

// Copies only the live state; the texts of each feature stay as built.
function applySwitchStates(features, states) {
  var changed = false;
  Object.keys(states || {}).forEach(function(name) {
    var have = features && features[name], now = states[name];
    if (!have || !now || typeof now !== 'object' || typeof now.enabled !== 'boolean') return;
    var before = JSON.stringify([have.enabled, have.source, have.locked_by || null]);
    have.enabled = now.enabled;
    if (now.source) {
      have.source = now.source;
      if (now.locked_by) have.locked_by = now.locked_by; else delete have.locked_by;
    }
    if (before !== JSON.stringify([have.enabled, have.source, have.locked_by || null])) changed = true;
  });
  return changed;
}

function lockedSwitchHtml(name, f, esc) {
  if (f.source !== 'env') return '';
  var lock = f.locked_by || {};
  var text = 'This switch is locked: <code>' + esc(lock.var || 'an environment variable') + '</code> in ' +
    esc(lock.place || 'your settings') + ' decides it.';
  if (!lock.can_unlock) {
    return '<div class="switch-lock">' + text + (lock.in_file ? ' Remove that line there' : ' Remove it there and start a new session') + ' to use the switch.</div>';
  }
  return '<div class="switch-lock">' + text +
    ' <button type="button" class="cmd-toast-btn" data-switch-unlock="' + esc(name) + '">Unlock</button>' +
    '<div class="switch-lock-ask" hidden>Unlocking removes that one line from the file. The feature stays ' +
    (f.enabled ? 'on' : 'off') + ', and the switch works from then on. Sessions that are already open keep the old setting. ' +
    '<button type="button" class="cmd-toast-btn" data-switch-unlock-yes="' + esc(name) + '">Remove the line</button> ' +
    '<button type="button" class="cmd-toast-btn secondary" data-switch-unlock-no="1">Cancel</button></div></div>';
}

function bindFeatureSwitches(el, features, page) {
  function send(name, enabled, unlock, row, undo) {
    if (row) { row.style.opacity = '0.5'; row.setAttribute('aria-busy', 'true'); }
    var body = { name: name, enabled: enabled };
    if (unlock) body.unlock = true;
    return sendSwitch(page, '/api/v5/toggle', body)
      .then(function(resp) {
        if (resp.v5_features) applySwitchStates(features, resp.v5_features);
        if (!resp.ok) throw new Error(switchFailure(resp));
        page.render(name);
        switchToast(resp.msg || (enabled ? 'Turned on.' : 'Turned off.'));
      })
      .catch(function(err) {
        if (row) { row.style.opacity = '1'; row.removeAttribute('aria-busy'); }
        undo();
        page.fail(err.message);
      });
  }
  function terminal(name, enabled, unlock) {
    page.terminal('v5 ' + (enabled ? 'enable' : 'disable') + ' ' + name + (unlock ? ' --unlock' : ''));
  }
  el.querySelectorAll('[data-v5-name]').forEach(function(input) {
    input.addEventListener('change', function() {
      if (input.disabled) return;
      var name = input.dataset.v5Name, enabled = input.checked;
      if (!page.live()) { input.checked = !enabled; terminal(name, enabled); return; }
      input.disabled = true; // one click, one request
      send(name, enabled, false, input.closest('.hook-row'), function() {
        input.disabled = false;
        input.checked = !enabled;
      });
    });
  });
  el.querySelectorAll('[data-switch-unlock]').forEach(function(open) {
    var box = open.closest('.switch-lock'), ask = box.querySelector('.switch-lock-ask');
    var yes = box.querySelector('[data-switch-unlock-yes]');
    open.addEventListener('click', function() { ask.hidden = false; open.hidden = true; yes.focus(); });
    box.querySelector('[data-switch-unlock-no]').addEventListener('click', function() {
      ask.hidden = true; open.hidden = false; open.focus();
    });
    yes.addEventListener('click', function() {
      var name = open.dataset.switchUnlock, on = !!features[name].enabled;
      if (!page.live()) { terminal(name, on, true); return; }
      yes.disabled = true;
      send(name, on, true, open.closest('.hook-row'), function() { yes.disabled = false; });
    });
  });
}

// The page is a file built earlier. Ask what is saved now; an older server has no answer.
function refreshFeatureSwitches(features, page) {
  var asked = switchClicks;
  return page.post('/api/v5/states', {})
    .then(function(r) { return r.ok ? r.json() : null; })
    .then(function(resp) {
      if (!resp || !resp.ok || asked !== switchClicks) return;
      var lists = page.lists(resp.manage);
      if (applySwitchStates(features, resp.v5_features) || lists) page.render();
    })
    .catch(function() {});
}
