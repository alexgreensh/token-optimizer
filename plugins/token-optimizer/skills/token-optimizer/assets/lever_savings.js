/* ========== PER-LEVER SAVINGS (assets/lever_savings.js) ==========
 * Renders per-user savings levers as separate lines with explicit
 * [measured] / [observed] / [estimated] badges, or "not measured yet" when no
 * action has been observed in this user's sessions. Keeps observed and
 * estimated tiers strictly separate and never fabricates zero or a guess.
 * Also owns the estimated-band lever rows and method notes used by
 * savings_story.js so savings_story.js stays under the 1,000-line limit.
 * Inlined into dashboard.html by scripts/dashboard_assets.py.
 */
function leverEstimatedRows(s, est, num) {
  var kwUsd = num(est.keepwarm_estimated);
  var pcr = s.postcompact_restore_savings || {};
  var pcrUsd = num(est.postcompact_restore_savings);
  var prr = s.postcompact_reread_savings || {};
  var prrUsd = num(est.postcompact_reread_savings);
  return [
    { key: 'autocompact_window_estimated', label: 'Earlier auto-compact', usd: num(est.autocompact_window_estimated), tok: 0, on: num(est.autocompact_window_estimated) !== 0 },
    { key: 'keepwarm_estimated', label: 'Keep-warm net', usd: kwUsd, tok: 0, on: kwUsd !== 0 },
    { key: 'cache_prefix_stabilized_estimated', label: 'Cache prefix stabilized', usd: num(est.cache_prefix_stabilized_estimated), tok: num((s.cache_prefix_stabilized_estimated || {}).tokens_saved), on: num(est.cache_prefix_stabilized_estimated) !== 0 },
    { key: 'attachment_waste_estimated', label: 'Attachment waste avoided', usd: num(est.attachment_waste_estimated), tok: num((s.attachment_waste_estimated || {}).tokens_saved), on: num(est.attachment_waste_estimated) !== 0 },
    { key: 'task_boundary_restart_estimated', label: 'Task-boundary clean restarts', usd: num(est.task_boundary_restart_estimated), tok: num((s.task_boundary_restart_estimated || {}).tokens_saved), on: num(est.task_boundary_restart_estimated) !== 0 },
    { key: 'postcompact_restore_savings', label: pcr.label || 'Lean post-compact restore', usd: pcrUsd, tok: num(pcr.tokens_saved), on: pcrUsd !== 0 },
    { key: 'postcompact_reread_savings', label: prr.label || 'Post-compact re-read guide', usd: prrUsd, tok: num(prr.tokens_saved), on: prrUsd !== 0 }
  ];
}

function leverMethodNotesHtml(s, num, centsFn, countN) {
  var out = '';
  if (num((s.autocompact_window_estimated || {}).events)) {
    out += '<p>Earlier auto-compact (estimated): when Claude Code compacts earlier because of a smaller window, we count the text later requests no longer carried, until the old window would have compacted too, minus what the extra compactions cost. Sessions that lose count in full.</p>';
  }
  if (num((s.cold_guard_estimated || {}).events)) {
    out += '<p>Cold-session guard: ' + centsFn(s.cold_guard_estimated.cost_saved_usd) + ' (estimated, net of handover writes).</p>';
  }
  if (num((s.attachment_waste_estimated || {}).events)) {
    out += '<p>Attachment waste avoided: ' + centsFn(s.attachment_waste_estimated.cost_saved_usd) + ' (' + countN(s.attachment_waste_estimated.events, 'event') + ').</p>';
  }
  if (num((s.task_boundary_restart_estimated || {}).events)) {
    out += '<p>Task-boundary clean restarts: ' + centsFn(s.task_boundary_restart_estimated.cost_saved_usd) + ' (' + countN(s.task_boundary_restart_estimated.events, 'fresh start') + ', net of handover writes).</p>';
  }
  if (num((s.postcompact_restore_savings || {}).events)) {
    var p = s.postcompact_restore_savings;
    var tier = p.tier === 'measured' ? 'measured' : 'estimated';
    out += '<p>Lean post-compact restore: ' + centsFn(p.cost_saved_usd) + ' (' + countN(p.events, 'restore') + ', ' + esc(tier) + '). Compared with a longer note that was never sent, so it is not in the total.</p>';
  }
  if (num((s.postcompact_reread_savings || {}).events)) {
    var pr = s.postcompact_reread_savings;
    out += '<p>Post-compact re-read guide: ' + centsFn(pr.cost_saved_usd) + ' (' + countN(pr.events, 're-read') + ', estimated, net of ranged reads and steer turns).</p>';
  }
  return out;
}

function leverSavingsHtml(data) {
  var s = (data && data.savings) || {};
  var raw = s.lever_savings;
  if (!raw || typeof raw !== 'object') return '';
  var order = [
    { key: 'carry_result_shrink', label: 'Lossless tool-result shrink', defTier: 'measured' },
    { key: 'tool_loading', label: 'Tools loaded on demand', defTier: 'measured' },
    { key: 'listing_trim', label: 'Shorter MCP guides', defTier: 'measured' },
    { key: 'skill_bodies', label: 'Shorter skills after a compaction', defTier: 'measured' },
    { key: 'unused_setup', label: 'Unused-setup trims', defTier: 'estimated' },
    { key: 'cache_write_policy', label: 'Cache-write policy & breaks', defTier: 'estimated' },
    { key: 'keepwarm', label: 'Keep-warm across breaks', defTier: 'estimated' },
    { key: 'shared_prefix', label: 'Shared session listings', defTier: 'estimated' },
    { key: 'suggestion_pause', label: 'Unused prompt guesses', defTier: 'estimated' },
    { key: 'skill_listing_policy', label: 'Skill-listing policy', defTier: 'measured' }
  ];
  // Off by default, so its line appears only once something was booked (SHOWN_ONCE_BOOKED in lever_savings.py).
  if (!(Number((raw.skill_bodies || {}).events) > 0)) {
    order = order.filter(function(spec) { return spec.key !== 'skill_bodies'; });
  }
  var pcrItem = raw.postcompact_restore || s.postcompact_restore_savings;
  if (pcrItem && typeof pcrItem === 'object') {
    order.push({ key: 'postcompact_restore', label: pcrItem.label || 'Lean post-compact restore', defTier: 'estimated', item: pcrItem });
  }
  var prrItem = raw.postcompact_reread || s.postcompact_reread_savings;
  if (prrItem && typeof prrItem === 'object') {
    order.push({ key: 'postcompact_reread', label: prrItem.label || 'Post-compact re-read guide', defTier: 'estimated', item: prrItem });
  }
  function fmtUsd(v) {
    if (!isFinite(Number(v))) return 'not measured yet';
    var a = Math.max(0, Number(v)), digits = (a > 0 && a < 0.005) ? 4 : 2;  // a saving never shows below zero
    return '$' + a.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }
  function fmtTok(v) {
    var a = Number(v);
    if (!isFinite(a) || a <= 0) return '';
    if (a >= 1e9) return (a / 1e9).toFixed(2) + 'B tokens';
    if (a >= 1e6) return (a / 1e6).toFixed(1) + 'M tokens';
    if (a >= 1e3) return Math.round(a / 1e3) + 'K tokens';
    return Math.round(a).toLocaleString('en-US') + (Math.round(a) === 1 ? ' token' : ' tokens');
  }
  // A missing tier is shown as estimated, never as the stronger claim.
  function renderRow(key, label, item) {
    var ok = item.status === 'ok' && item.cost_saved_usd != null && isFinite(Number(item.cost_saved_usd));
    if (key === 'skill_listing_policy' && item.tier !== 'measured') {
      ok = false;
    }
    if (!ok) {
      return '<li data-lever="' + esc(key) + '"><span>' + esc(label) +
        '</span><span class="st-v st-sub">not measured yet</span></li>';
    }
    var tier = (item.tier === 'measured' || item.tier === 'observed') ? item.tier : 'estimated';
    var usdVal = Number(item.cost_saved_usd);
    var tokText = fmtTok(item.tokens_saved);
    var ev = Math.round(Number(item.events) || 0);
    var subParts = [];
    if (tokText) subParts.push(tokText);
    if (item.avoided_rewrite_usd != null && item.ping_cost_usd != null &&
        isFinite(Number(item.avoided_rewrite_usd)) && isFinite(Number(item.ping_cost_usd))) {
      subParts.push('after the cost of keeping it warm');
    }
    if (key !== 'skill_listing_policy' && tier === 'measured' && item.estimated_events > 0 && item.estimated_usd != null && isFinite(Number(item.estimated_usd))) {
      subParts.push('plus ' + fmtUsd(item.estimated_usd) + ' [estimated] separate');
    }
    if (item.cohort_ttl_events > 0 && item.cohort_ttl_usd != null && isFinite(Number(item.cohort_ttl_usd))) {
      subParts.push('cohort TTL ' + fmtUsd(item.cohort_ttl_usd) + ' [estimated]');
    }
    if (ev > 0) subParts.push(ev.toLocaleString('en-US') + (ev === 1 ? ' event' : ' events'));
    if (key === 'postcompact_restore') subParts.push('against a longer note, not in the total');
    if (Array.isArray(item.tools) && item.tools.length) subParts.push('waiting behind ToolSearch: ' + item.tools.join(', '));
    if (item.guides) {
      subParts.push('last session: ' + item.guides + (item.guides === 1 ? ' MCP server' : ' MCP servers'));
    }
    var sub = subParts.length ? '<span class="st-sub">' + esc(subParts.join(' · ')) + '</span>' : '';
    return '<li data-lever="' + esc(key) + '" data-tier="' + esc(tier) + '"><span>' + esc(label) + sub +
      '</span><span class="st-v">' + esc(fmtUsd(usdVal)) +
      ' <span class="st-sub">[' + esc(tier) + ']</span></span></li>';
  }
  var rows = order.map(function(spec) {
    var item = spec.item || raw[spec.key] || {};
    return renderRow(spec.key, item.label || spec.label, item);
  });
  // The savings summary sends these two without a status: any event counts as one.
  function attachmentRow(key, label, tier) {
    var item = raw[key] || s[key];
    if (!item || typeof item !== 'object') return;
    var status = item.status == null && Number(item.events) > 0 ? 'ok' : item.status;
    rows.push(renderRow(key, item.label || label, Object.assign({}, item, { status: status, tier: item.tier || tier })));
  }
  attachmentRow('attachment_waste_observed', 'Attachment repeats deduped', 'observed');
  attachmentRow('attachment_waste_estimated', 'Attachment hygiene avoided', 'estimated');
  // Counted rows first, biggest on top; the rest wait in a fold.
  function fold(title, body) { return '<details class="fold"><summary>' + title + '</summary><div class="fold__body">' + body + '</div></details>'; }
  var days = Number(s.period_days) || 30, waiting = rows.filter(function(r) { return r.indexOf('not measured yet</span></li>') >= 0; });
  var counted = rows.filter(function(r) { return waiting.indexOf(r) < 0; }).map(function(r) {
    return { html: r, usd: Number(((/<span class="st-v">\$([\d,.]+)/.exec(r) || [])[1] || '0').replace(/,/g, '')) };
  }).sort(function(a, b) { return b.usd - a.usd; }).map(function(r) { return r.html; });
  return '<div class="card st-card st-levers" data-card="lever-savings">' +
    '<h2 class="st-h">Savings by feature, last ' + (days === 1 ? '1 day' : days + ' days') + '</h2>' +
    (counted.length ? '<ul class="st-rows">' + counted.join('') + '</ul>' : '') +
    (waiting.length ? fold(waiting.length + (counted.length ? ' more' : '') + ', not measured yet', '<ul class="st-rows">' + waiting.join('') + '</ul>') : '') +
    fold('How this is counted', '<p>Counted only after each action runs in your sessions, priced at each session&rsquo;s model and cache state. Unused-setup trims count only after you apply them. Tools you hardly use stay listed by name and load when needed; TOKEN_OPTIMIZER_TOOL_LOADING=0 keeps them all in front. MCP servers you hardly use are announced by their first sentence and explained in full on first use; TOKEN_OPTIMIZER_LISTING_TRIM=0 announces them all in full. Observed and estimated tiers are kept separate.</p>') +
    '</div>';
}
