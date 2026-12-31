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

// Use the same sources as the period headline. Lever summaries also contain
// comparisons and overlapping measurements, so they only supply row details.
function leverHeadlineRows(s, routing) {
  var action = s.action_savings || {}, estimates = action.estimates_usd || {};
  var raw = s.lever_savings || {}, rows = [];
  var measuredKeys = { tool_schema_deferral: 'tool_loading' };
  var estimateKeys = { keepwarm_estimated: 'keepwarm', shared_prefix_estimated: 'shared_prefix',
    suggestion_skipped_estimated: 'suggestion_pause', structural_estimated: 'setup_estimated' };
  var labels = {
    behavioral_estimate: 'Repeated loops avoided', contamination_exit: 'Contaminated sessions ended',
    handover_rerun: 'Work carried forward', resume_lean_verified: 'Lean resumes',
    structural_estimated: 'Setup cleanup', nudge_followed: 'Followed nudges',
    hint_followed: 'Followed hints', cold_guard_estimated: 'Cold-session guard',
    cache_ttl_policy_estimated: 'Cache-write policy', cache_break_avoided_estimated: 'Cache breaks avoided',
    suggestion_skipped_estimated: 'Unused prompt guesses', shared_prefix_estimated: 'Shared session listings',
    mod_fresh_estimated: 'Fresh sessions after handover', verbosity_output_estimated: 'Shorter answers'
  };
  leverEstimatedRows(s, estimates, Number).forEach(function(row) { labels[row.key] = row.label; });
  labels.keepwarm_estimated = 'Keep-warm across breaks';

  function add(key, label, usd, tier, item) {
    if (!(Number(usd) > 0) || !isFinite(Number(usd))) return;
    rows.push({ key: key, label: label, item: Object.assign({}, item, {
      status: 'ok', tier: tier, cost_saved_usd: Number(usd)
    }) });
  }
  Object.keys(s.by_category || {}).forEach(function(key) {
    if (key.indexOf('verbosity') === 0) return;
    var item = s.by_category[key] || {}, id = measuredKeys[key] || key, detail = raw[id] || {};
    // Setup trims are booked under the structural category. Its event count is per session,
    // so the trim summary names the row when both hold the same amount.
    var trims = raw.unused_setup || {};
    if (key.indexOf('structural') === 0 && trims.status === 'ok' && Math.abs(Number(trims.cost_saved_usd) - Number(item.cost_saved_usd)) < 0.01) {
      add('unused_setup', 'Unused-setup trims', item.cost_saved_usd, trims.tier === 'measured' ? 'measured' : 'estimated', trims);
      return;
    }
    var label = detail.label || item.label || (s.category_labels || {})[key] || key.replace(/_/g, ' ');
    add(id, label, item.cost_saved_usd, s.repriced_to_session_mix && !raw[id] ? 'estimated' : 'measured',
      Object.assign({}, detail, item));
  });
  Object.keys(estimates).forEach(function(key) {
    var id = estimateKeys[key] || key;
    var item = Object.assign({}, raw[id], s[key]);
    if (key === 'structural_estimated') item = (s.structural_detail || {}).estimated || {};
    add(id, labels[key] || item.label || key.replace(/_/g, ' '), estimates[key], 'estimated', item);
  });
  add('class_premium', 'Cache-write pricing adjustment', action.class_premium_usd, 'measured', { events: action.class_premium_events });
  if (action.reread_available !== false) {
    add('rereads', 'Re-reads avoided', action.reread_usd, 'estimated', { tokens_saved: (s.token_headline || {}).reread_tokens });
  }
  add('routing', 'Model routing', routing, (s.model_routing || {}).evidence === 'measured' ||
    Number(action.routing_measured_usd) === routing ? 'measured' : 'estimated', s.model_routing);
  return rows;
}

function leverSavingsHtml(data, headline, routing) {
  var s = (data && data.savings) || {};
  var action = s.action_savings || {};
  if (headline == null && (s.overall_headline || action.total_usd != null)) {
    routing = s.overall_headline ? Math.max(0, Number(action.routing_usd) || 0) : 0;
    headline = (Number(action.total_usd) || 0) + routing;
  }
  var hasHeadline = headline != null;
  if (!s.lever_savings && !hasHeadline) return '';
  var raw = s.lever_savings || {};
  var order = [
    { key: 'carry_result_shrink', label: 'Lossless tool-result shrink' },
    { key: 'tool_loading', label: 'Tools loaded on demand' },
    { key: 'listing_trim', label: 'Shorter MCP guides' },
    { key: 'skill_bodies', label: 'Shorter skills after a compaction' },
    { key: 'unused_setup', label: 'Unused-setup trims' },
    { key: 'cache_write_policy', label: 'Cache-write policy & breaks' },
    { key: 'keepwarm', label: 'Keep-warm across breaks' },
    { key: 'shared_prefix', label: 'Shared session listings' },
    { key: 'suggestion_pause', label: 'Unused prompt guesses' },
    { key: 'skill_listing_policy', label: 'Skill-listing policy' }
  ];
  // Off by default, so its line appears only once something was booked (SHOWN_ONCE_BOOKED in lever_savings.py).
  if (!(Number((raw.skill_bodies || {}).events) > 0)) {
    order = order.filter(function(spec) { return spec.key !== 'skill_bodies'; });
  }
  var pcrItem = raw.postcompact_restore || s.postcompact_restore_savings;
  if (pcrItem && typeof pcrItem === 'object') {
    order.push({ key: 'postcompact_restore', label: pcrItem.label || 'Lean post-compact restore', item: pcrItem });
  }
  var prrItem = raw.postcompact_reread || s.postcompact_reread_savings;
  if (prrItem && typeof prrItem === 'object') {
    order.push({ key: 'postcompact_reread', label: prrItem.label || 'Post-compact re-read guide', item: prrItem });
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
    if (usdVal <= 0 && !hasHeadline && key !== 'keepwarm') usdVal = 0;  // switched on and used, and never a loss
    else if (usdVal <= 0) {
      return key === 'keepwarm' && item.ping_cost_usd != null
        ? '<li data-lever="keepwarm"><span>' + esc(label) + '</span><span class="st-sub">after the cost of keeping it warm</span></li>' : '';
    }
    var tokText = fmtTok(item.tokens_saved);
    var ev = Math.round(Number(item.events) || 0);
    var subParts = [];
    if (tokText) subParts.push(tokText);
    if (item.avoided_rewrite_usd != null && item.ping_cost_usd != null &&
        isFinite(Number(item.avoided_rewrite_usd)) && isFinite(Number(item.ping_cost_usd))) {
      subParts.push('after the cost of keeping it warm');
    }
    if (!hasHeadline && key !== 'skill_listing_policy' && tier === 'measured' && item.estimated_events > 0 && item.estimated_usd != null && isFinite(Number(item.estimated_usd))) {
      subParts.push('plus ' + fmtUsd(item.estimated_usd) + ' [estimated] separate');
    }
    if (!hasHeadline && item.cohort_ttl_events > 0 && item.cohort_ttl_usd != null && isFinite(Number(item.cohort_ttl_usd))) {
      subParts.push('cohort TTL ' + fmtUsd(item.cohort_ttl_usd) + ' [estimated]');
    }
    if (ev > 0) subParts.push(ev.toLocaleString('en-US') + (ev === 1 ? ' event' : ' events'));
    if (!hasHeadline && key === 'postcompact_restore') subParts.push('against a longer note, not in the total');
    if (Array.isArray(item.tools) && item.tools.length) subParts.push('waiting behind ToolSearch: ' + item.tools.join(', '));
    if (item.guides) {
      subParts.push('last session: ' + item.guides + (item.guides === 1 ? ' MCP server' : ' MCP servers'));
    }
    var sub = subParts.length ? '<span class="st-sub">' + esc(subParts.join(' · ')) + '</span>' : '';
    return '<li data-lever="' + esc(key) + '" data-tier="' + esc(tier) + '"><span>' + esc(label) + sub +
      '</span><span class="st-v">' + esc(fmtUsd(usdVal)) +
      ' <span class="st-sub">[' + esc(tier) + ']</span></span></li>';
  }
  var counted = [], waiting = [], remainder = '', smaller = '';
  if (hasHeadline) {
    var rows = leverHeadlineRows(s, routing).sort(function(a, b) {
      return b.item.cost_saved_usd - a.item.cost_saved_usd;
    });
    var total = rows.reduce(function(sum, row) { return sum + row.item.cost_saved_usd; }, 0);
    var balance = headline - total;
    var hasDeductions = balance < -0.00005 || Object.values(action.estimates_usd || {}).some(function(value) {
      return value < 0;
    }) || Object.entries(s.by_category || {}).some(function(entry) {
      return entry[0].indexOf('verbosity') !== 0 && (entry[1] || {}).cost_saved_usd < 0;
    });
    if (balance >= 0.00005) {
      remainder = '<p class="st-sub">Other savings ' + esc(fmtUsd(balance)) + '</p>';
    }
    if (hasDeductions) remainder += '<p class="st-sub">The total is after what Token Optimizer itself uses.</p>';
    var small = rows.filter(function(row) { return row.item.cost_saved_usd < 1; });
    if (small.length < 3 || small.length === rows.length) small = [];
    counted = rows.slice(0, rows.length - small.length).map(function(row) { return renderRow(row.key, row.label, row.item); });
    if (small.length) {
      var smallTotal = small.reduce(function(sum, row) { return sum + row.item.cost_saved_usd; }, 0);
      smaller = fold(small.length + ' smaller savings, ' + esc(fmtUsd(smallTotal)) + ' together',
        '<ul class="st-rows">' + small.map(function(row) { return renderRow(row.key, row.label, row.item); }).join('') + '</ul>');
    }
    waiting = order.filter(function(spec) {
      return raw[spec.key] && raw[spec.key].status !== 'ok';
    }).map(function(spec) { return renderRow(spec.key, spec.label, raw[spec.key]); });
  } else {
    var legacy = order.map(function(spec) {
      return { key: spec.key, label: spec.label, item: spec.item || raw[spec.key] || {} };
    });
    // Older payloads without a period headline can still show lever activity.
    ['attachment_waste_observed', 'attachment_waste_estimated'].forEach(function(key) {
      var item = raw[key] || s[key];
      if (!item) return;
      var observed = key === 'attachment_waste_observed';
      legacy.push({ key: key, label: observed ? 'Attachment repeats deduped' : 'Attachment hygiene avoided',
        item: Object.assign({ status: Number(item.events) > 0 ? 'ok' : 'not_measured',
          tier: observed ? 'observed' : 'estimated' }, item) });
    });
    legacy.sort(function(a, b) { return (Number(b.item.cost_saved_usd) || 0) - (Number(a.item.cost_saved_usd) || 0); });
    legacy.forEach(function(row) {
      var html = renderRow(row.key, row.item.label || row.label, row.item);
      if (html) (html.indexOf('data-tier=') >= 0 ? counted : waiting).push(html);
    });
  }
  function fold(title, body) { return '<details class="fold"><summary>' + title + '</summary><div class="fold__body">' + body + '</div></details>'; }
  var days = Number(s.period_days) || 30;
  return '<div class="card st-card st-levers" data-card="lever-savings">' +
    '<h2 class="st-h">Savings by feature, last ' + days + (days === 1 ? ' day' : ' days') + '</h2>' +
    (counted.length ? '<ul class="st-rows">' + counted.join('') + '</ul>' : '') +
    smaller +
    remainder +
    (waiting.length ? fold(waiting.length + (counted.length ? ' more' : '') + ', not measured yet', '<ul class="st-rows">' + waiting.join('') + '</ul>') : '') +
    fold('How this is counted', '<p>Counted only after each action runs in your sessions, priced at each session&rsquo;s model and cache state. Unused-setup trims count only after you apply them. Tools you hardly use stay listed by name and load when needed; TOKEN_OPTIMIZER_TOOL_LOADING=0 keeps them all in front. MCP servers you hardly use are announced by their first sentence and explained in full on first use; TOKEN_OPTIMIZER_LISTING_TRIM=0 announces them all in full. Observed and estimated tiers are kept separate.</p>') +
    '</div>';
}
