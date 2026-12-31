/* ========== MANAGE SWITCHES (assets/manage_switches.js) ==========
 * The skill and MCP server switches on the live Manage tab, the figures on the
 * Overview card about switches that are off, and keyboard use of the page's
 * expandable rows. Inlined into dashboard.html by scripts/dashboard_assets.py.
 */
var MANAGE_PATHS = {'skill-off': '/api/skill/archive', 'skill-on': '/api/skill/restore',
  'mcp-off': '/api/mcp/disable', 'mcp-on': '/api/mcp/enable'};

// One click, one request. `pending` holds what differs from when the page opened.
function sendManageSwitch(input, pending, app, page) {
  var type = input.dataset.manageType, name = input.dataset.manageName, on = /-on$/.test(type);
  var row = input.closest('.hook-row'), key = type.split('-')[0] + ':' + name;
  if (input.disabled) return Promise.resolve();
  input.disabled = true;
  if (row) row.style.opacity = '0.4';
  switchClicks++;
  return switchReply(page.post(MANAGE_PATHS[type], { name: name, binding: input.dataset.binding }))
    .then(function(resp) {
      if (!resp.ok) throw new Error(switchFailure(resp));
      if (pending.has(key)) pending.delete(key); else pending.add(key);
      if (resp.manage) page.manage(resp.manage);
      switchToast(!pending.has(key) ? 'Back to how it was. No restart needed.'
        : (on ? 'Turned on.' : 'Turned off.') + ' Restart ' + app + ' to apply.' +
          (resp.manage ? '' : ' Reload the page to see the new list.'));
    })
    .catch(function(err) {
      input.disabled = false;
      input.checked = !on;
      if (row) row.style.opacity = '1';
      page.fail(err.message);
    });
}

// Skills of a Codex project depend on the folder, so only its servers are refreshed here.
function applyManageLists(have, now, runtime) {
  var changed = false;
  (runtime === 'codex' ? ['mcp_servers'] : ['skills', 'mcp_servers']).forEach(function(part) {
    if (!have || !now || !now[part] || JSON.stringify(have[part]) === JSON.stringify(now[part])) return;
    have[part] = now[part];
    changed = true;
  });
  return changed;
}

// Mirrors _get_v5_savings_recommendation() in _measure/lifecycle.py, from the switches as they are now.
function switchRecommendation(features) {
  var disabled = [], enabled = [], total = 0, optional = 0, worth = 0;
  Object.keys(features).forEach(function(name) {
    var f = features[name];
    if (name === 'keepwarm') return; // it has its own controls
    if (f.enabled) { enabled.push({ name: name, label: f.label }); return; }
    disabled.push({ name: name, label: f.label, impact_pct: f.impact_pct, value: f.value,
      risk_level: f.risk_level, recommended: f.recommended, source: f.source });
    if (f.recommended) { total += f.impact_pct; if (f.impact_pct) worth++; }
    else if (f.source !== 'env' && !f.unavailable) optional += f.impact_pct;
  });
  var text = total > 0
    ? 'Turn on ' + worth + ' more recommended ' + (worth === 1 ? 'feature' : 'features') + ' to save up to ' + total + '% more tokens per session'
    : 'Opt-in features can save up to ' + optional + '% more, with trade-offs.';
  return { total_disabled_impact_pct: total, aggressive_impact_pct: total + optional, disabled_features: disabled,
    enabled_features: enabled, recommendation: text, has_savings_available: total + optional > 0 };
}

// Switches in the skill, server and plan lists are named after the text beside them.
function labelSwitches(el) {
  el.querySelectorAll('input[type="checkbox"]:not([aria-label])').forEach(function(input) {
    var row = input.closest('.hook-row, .setting-row');
    var name = row && row.querySelector('.hook-label, .setting-title');
    if (name) input.setAttribute('aria-label', name.textContent.trim());
  });
}

// Rows that open on a click also open with Enter or Space.
function bindRowKeys(doc) {
  doc.addEventListener('keydown', function(e) {
    if ((e.key !== 'Enter' && e.key !== ' ') || !e.target.hasAttribute || !e.target.hasAttribute('data-opens')) return;
    e.preventDefault();
    e.target.click();
  });
}
