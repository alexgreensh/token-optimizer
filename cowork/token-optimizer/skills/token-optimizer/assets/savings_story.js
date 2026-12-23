// Savings story (U9): the Savings tab, top to bottom. Savings are big and
// confident; the measured / estimated breakdown lives only in the folds.
//   1. Hero band: the stored since-install total and its correction, with
//      the moving period and potential savings alongside it.
//   2. Transformation (when the payload says ok) and "Your limits go further".
//   3. Still on the table: computable opportunities per period, warm accent,
//      each with one action. Never part of a savings total.
//   4. The re-read card, cost per message only when it fell at least 10%, then
//      the caller's row of folds.
// healthNotesHtml() renders the parts that moved to the Health tab.
//
// Inlined into dashboard.html at generation by scripts/dashboard_assets.py.
// Every reader is fail-open: a missing or malformed field drops its row or
// card, never throws. With no session_effect it returns '' and the Savings
// tab keeps its previous layout.
function savingsStoryOn(data) {
  var se = data && data.savings && data.savings.session_effect;
  return !!(se && se.available);
}
function savingsStoryFmt() {
  function num(x) { var v = Number(x); return isFinite(v) ? v : 0; }
  return {
    num: num,
    has: function(x) { return x != null && x !== '' && isFinite(Number(x)); },
    // Whole dollars everywhere on the tab; cents stay in the ledger fold. A saving never
    // shows below zero: totals are netted from the signed numbers first, then floored here.
    usd: function(v) {
      v = Math.max(0, num(v));
      return v > 0 && v < 1 ? 'under $1' : '$' + Math.round(v).toLocaleString('en-US');
    },
    tok: function(v) {
      v = Math.max(0, num(v));
      if (v >= 1e9) return (v / 1e9).toFixed(2) + 'B';
      if (v >= 1e6) return (v / 1e6).toFixed(1) + 'M';
      if (v >= 1e3) return Math.round(v / 1e3) + 'K';
      return Math.round(v).toLocaleString('en-US');
    },
    pct: function(f) { return (Math.max(0, num(f)) * 100).toFixed(1).replace(/\.0$/, '') + '%'; },
    count: function(v) { return Math.round(num(v)).toLocaleString('en-US'); },
    day: function(iso) {
      if (!iso) return '';
      var d = new Date(String(iso).length <= 10 ? iso + 'T00:00:00' : iso);
      if (isNaN(d.getTime())) return '';
      return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
    },
    fold: function(summary, body, cls) {
      return '<details class="fold' + (cls ? ' ' + cls : '') + '"><summary>' + esc(summary) +
        '</summary><div class="fold__body">' + body + '</div></details>';
    }
  };
}

// A count with its noun: "1 event", "1,200 events".
function savingsN(v, one, many) {
  var n = savingsStoryFmt().count(v);
  return n + ' ' + (n === '1' ? one : (many || one + 's'));
}
// Rounded tokens with their noun: "1 token", "3.9M tokens".
function savingsTok(v) {
  var t = savingsStoryFmt().tok(v);
  return t + (t === '1' ? ' token' : ' tokens');
}
// Rows that count command output taken out of context. A re-expand puts output back, so it is not one.
function savingsRowLabel(key, label, v) {
  var output = /^(bash_|cmd_)/.test(key) || /^(build_output_compress|crossturn_dedup|pipe_compress|large_output_policy|codex_command_compress)$/.test(key);
  return label + (output && key !== 'bash_archive_reexpand' && Number((v || {}).tokens_saved) > 0 ? ', command output removed, before repeat-reads' : '');
}
// Reasons stored without their day never say "this day".
function savingsReason(change) {
  return String(change.reason).replace(/ for this day(?=\.?$)/, '');
}

// The hero rows: measured and estimated, each {key,label,usd,tok,why}. Shared
// by the hero card and the ledger fold. Largest remainder, display only: parts in whole units that add to their rounded total (ties go to the first part).
function savingsAllocate(values, unit) {
  var exact = values.map(function(v) { return Math.round(v / unit * 1e6) / 1e6; });
  var out = exact.map(Math.floor);
  var sum = exact.reduce(function(a, v) { return a + v; }, 0);
  var left = (sum < 0 ? -1 : 1) * Math.round(Math.abs(sum) + 1e-9) - out.reduce(function(a, v) { return a + v; }, 0);
  exact.map(function(v, i) { return [Math.round((v - out[i]) * 1e6), i]; })
    .sort(function(a, b) { return b[0] - a[0] || a[1] - b[1]; })
    .slice(0, Math.max(0, left)).forEach(function(p) { out[p[1]] += 1; });
  return out;
}

// The 30-day rows in cents, for both folds: every row, then routing, adds to the total.
function savingsBandCents(B, routing) {
  var rows = B.measured.concat(B.estimated, B.ownCost > 0 ? [{ usd: -B.ownCost }] : []);
  var c = savingsAllocate(rows.map(function(r) { return Number(r.usd) || 0; }).concat([routing]), 0.01);
  rows.forEach(function(r, i) { r.cents = c[i]; });
  return { routing: c[rows.length], total: c.reduce(function(a, v) { return a + v; }, 0), cost: c.reduce(function(a, v) { return a + Math.max(0, -v); }, 0) / 100 };
}

// What the entries below zero take off, as a positive amount: a cost must not hide a saving on the same line.
function savingsCosts(est, shown) { return Object.keys(est || {}).reduce(function(a, k) { return a + (shown && shown.indexOf(k) >= 0 ? 0 : Math.max(0, -savingsStoryFmt().num(est[k]))); }, 0); }
function savingsEarlyLoss(est) { return Math.round(Math.max(0, -savingsStoryFmt().num((est || {}).autocompact_window_estimated)) * 100) / 100; }
function savingsStoryBands(data) {
  var f = savingsStoryFmt(), num = f.num, has = f.has;  var s = (data && data.savings) || {};
  var as = s.action_savings || {}, th = s.token_headline || {}, sd = s.structural_detail || {}, orr = s.output_reread || {};
  var measuringNames = [];
  var trimLedger = sd.method === 'trim_ledger';
  var trims = trimLedger ? (sd.trims || []).filter(function(t) { return t && !t.closed_at && num(t.tokens_per_call) > 0; }) : [];
  function trimName(tier) {
    var group = trims.filter(function(x) { return (x.source === 'attested' || x.tier === 'estimated') === (tier === 'estimated'); })
      .sort(function(a, b) { return String(b.ts).localeCompare(String(a.ts)); });
    var t = group[0], when = t && group.every(function(x) { return String(x.ts).slice(0, 10) === String(t.ts).slice(0, 10); }) ? f.day(t.ts) : '';
    var stepped = group.some(function(x) { return x.step_measured; });
    return 'Setup cleanup' + (when ? ', ' + when : '') + (tier === 'estimated' ? (t && t.source === 'dated_archive' ? ' (realized, archive estimate)' : ' (realized, your figure)') : stepped ? ' (realized, measured)' : ' (realized, recorded)');
  }
  var trimMeasuredUsd = trimLedger ? num(sd.cost_saved_usd) : 0;
  var trimMeasuredTok = trimLedger ? num(sd.tokens_saved) : 0;
  var trimEst = (trimLedger && sd.estimated) || {};
  var est = as.estimates_usd || {};
  var outputInEst = num(est.verbosity_output_estimated);
  var trimInEst = num(est.structural_estimated);
  var reloadTok = num(th.reload_avoided_tokens);
  var removedTok = has(th.context_removed_tokens)
    ? num(th.context_removed_tokens) + num(th.output_not_generated_tokens)
    : num(th.removed_tokens) - reloadTok;
  var measured = [
    { key: 'context', label: 'Context removed', usd: num(as.logged_usd) - trimMeasuredUsd + num(as.class_premium_usd),
      tok: removedTok - trimMeasuredTok, on: has(as.logged_usd), known: true },
    { key: 'rereads', label: 'Re-reads avoided', usd: as.reread_usd, tok: th.reread_tokens, modeled: true,
      on: as.reread_available !== false && has(as.reread_usd), known: as.reread_available !== false },
    { key: 'setup_measured', label: trimName('measured'), usd: trimMeasuredUsd, tok: trimMeasuredTok, on: trimLedger && trimMeasuredUsd > 0, known: trimLedger }
  ];
  // Tokens count once per row whether or not a price is known (H22).
  var knownRows = measured.filter(function(r) { return r.known && num(r.tok) !== 0; });
  var leverRows = typeof leverEstimatedRows === 'function' ? leverEstimatedRows(s, est, num) : [
    ['autocompact_window_estimated', 'Earlier auto-compact'], ['keepwarm_estimated', 'Keep-warm net'],
    ['cache_prefix_stabilized_estimated', 'Cache prefix stabilized'], ['attachment_waste_estimated', 'Attachment waste avoided'],
    ['task_boundary_restart_estimated', 'Task-boundary clean restarts'], ['postcompact_restore_savings', 'Lean post-compact restore']
  ].map(function(sp) { return { key: sp[0], label: sp[1], usd: num(est[sp[0]]), tok: sp[0] === 'keepwarm_estimated' ? 0 : num((s[sp[0]] || {}).tokens_saved), on: num(est[sp[0]]) !== 0 }; });
  var earlyCost = savingsEarlyLoss(est), leverUsd = leverRows.reduce(function(a, r) { if (earlyCost && r.key === 'autocompact_window_estimated') { r.usd = 0; r.keep = true; } return a + num(r.usd); }, 0);
  var ownCost = savingsCosts(est, leverRows.filter(function(r) { return !r.keep; }).map(function(r) { return r.key; }).concat('verbosity_output_estimated', 'structural_estimated'));
  var otherEstUsd = num(as.estimated_usd) - outputInEst - trimInEst - leverUsd + ownCost;
  var estimated = [
    { key: 'setup_estimated', label: trimName('estimated'), usd: trimInEst, tok: trimEst.tokens_saved, on: trimInEst > 0 },
    { key: 'output_reread', label: 'Shorter answers, not re-read', usd: outputInEst, tok: orr.tokens_saved, on: outputInEst > 0, why: orr.control_net == null && orr.available ? 'Not yet compared against sessions without the nudge.' : '' }
  ].concat(leverRows, [{ key: 'other', label: 'Other estimates', usd: otherEstUsd, tok: reloadTok, on: Math.abs(otherEstUsd) > 0, why: 'Loops stopped, followed hints, handovers and resumes.' }]);
  function live(rows) {
    return rows.filter(function(r) { return r.on && (r.keep || num(r.usd) !== 0); })
      .sort(function(a, b) { return num(b.usd) - num(a.usd); });
  }
  measured = live(measured); estimated = live(estimated);
  if (!trimLedger) measuringNames.push('setup cleanup');
  if (!orr.available && !has(orr.cost_saved_usd)) measuringNames.push('shorter answers that are not re-read');
  function sum(rows, k) { return rows.reduce(function(a, r) { return a + num(r[k]); }, 0); }
  var mUsd = sum(measured, 'usd'), eUsd = sum(estimated, 'usd');
  var totalUsd = mUsd + eUsd - ownCost, totalTok = sum(knownRows, 'tok') + sum(estimated, 'tok');
  var unpriced = knownRows.filter(function(r) { return measured.indexOf(r) < 0; });
  return { measured: measured, estimated: estimated, measuringNames: measuringNames, trimLedger: trimLedger, trims: trims,
           mUsd: mUsd, eUsd: eUsd, ownCost: ownCost, earlyCost: earlyCost, netted: otherEstUsd < -0.005, totalUsd: totalUsd, totalTok: totalTok, unpricedTok: sum(unpriced, 'tok'),
           modeledTok: sum(knownRows.filter(function(r) { return r.modeled; }), 'tok') };
}

function savingsStoryHtml(data, extras) {
  if (!savingsStoryOn(data)) return '';
  extras = extras || {};
  var f = savingsStoryFmt(), num = f.num, has = f.has, usd = f.usd, tok = f.tok, pct = f.pct, count = f.count;
  var s = data.savings || {};
  var se = s.session_effect || {};
  var ps = se.per_session || {};
  var places = ps.by_place || {}, local = places.local || {}, cloud = places.cloud || {};
  var cov = se.coverage || {};
  var fleet = se.fleet || {};
  var as = s.action_savings || {};
  var th = s.token_headline || {};
  var cp = s.counted_period || {};
  var sd = s.structural_detail || {};
  var orr = s.output_reread || {};
  var mr = s.model_routing || {};
  var days = Number(s.period_days) || 30;
  var out = '';

  // ---- 1. Hero: the stored lifetime amount leads. The split stays in the fold. ----
  // Setup cleanup recorded by the trim ledger sits inside logged_usd (the
  // structural pool always has), so it is its own row, taken out of
  // "Context removed" once.
  var B = savingsStoryBands(data);
  var trimLedger = B.trimLedger, trims = B.trims, measured = B.measured, estimated = B.estimated;
  var mUsd = B.mUsd, eUsd = B.eUsd, totalUsd = B.totalUsd, totalTok = B.totalTok;
  var routing30 = has(mr.realized_cost_usd) ? num(mr.realized_cost_usd) : num(as.routing_usd);
  if (mr.evidence === 'pending' || mr.evidence === 'unavailable' || routing30 < 0) routing30 = 0;
  var bigTotal = totalUsd + routing30, bandCents = savingsBandCents(B, routing30);
  var overall = s.overall_headline;
  function sum(rows, k) { return rows.reduce(function(a, r) { return a + num(r[k]); }, 0); }
  if (overall || measured.length || estimated.length || totalTok !== 0 || routing30 !== 0) {
    function cents(rows) { return rows.reduce(function(n, r) { return n + r.cents; }, 0); }
    function table(title, rows) {
      if (!rows.length) return '';
      return '<p><strong>' + title + ', ' + savingsCents(cents(rows) / 100) + '</strong></p><ul>' + rows.map(function(r) {
        return '<li>' + esc(r.label) + ': ' + savingsCents(r.cents / 100) + (num(r.tok) > 0 ? ', ' + savingsTok(r.tok) : '') +
          (r.why ? '. ' + esc(r.why) : '') + '</li>';
      }).join('') + '</ul>';
    }
    var overhead = se.overhead || {};
    var carry = s.lean_resume_carry || {};
    var incomplete = cp.pricing_complete === false || as.reread_pricing_complete === false || as.pricing_complete === false;
    var archive = (s.by_category || {}).tool_archive;
    var builtinGrep = (s.by_category || {}).builtin_grep;
    var builtinGlob = (s.by_category || {}).builtin_glob;
    var bigRead = (s.by_category || {}).big_read_preview;
    var bigReadLabel = ((s.category_labels || {}).big_read_preview) || 'Big non-code read previews';
    var bashExpand = (s.by_category || {}).bash_archive_reexpand;
    var bashNet = Object.keys(s.by_category || {}).reduce(function(n, k) {
      return n + ((/^bash_/.test(k) || /^cmd_/.test(k) || k === 'build_output_compress' || k === 'crossturn_dedup' || k === 'pipe_compress' || k === 'large_output_policy') ? num((s.by_category[k] || {}).cost_saved_usd) : 0);
    }, 0);
    var catFallback = {
      crossturn_dedup: 'Cross-turn dedup',
      bash_search_noise_fold: 'Bash search noise folding',
      tool_archive: 'Tool replacements',
      bash_compress_pipeline: 'Bash compress (pipelines)',
      bash_compress_search: 'Bash compress (search results)',
      build_output_compress: 'Build output compression',
      large_output_policy: 'Large Bash output policy'
    };
    var catRows = Object.keys(s.by_category || {}).filter(function(k) {
      var v = s.by_category[k];
      return v && (num(v.tokens_saved) > 0 || num(v.events) > 0) && k !== 'structural_savings';
    }).sort(function(a, b) {
      return num((s.by_category[b] || {}).tokens_saved) - num((s.by_category[a] || {}).tokens_saved);
    }).map(function(k) {
      var v = s.by_category[k] || {};
      var lbl = v.label || catFallback[k] || k;
      return '<li>' + esc(savingsRowLabel(k, lbl, v)) + ': ' + savingsTok(v.tokens_saved) + ' (' + savingsN(v.events, 'event') +
        (num(v.cost_saved_usd) > 0 ? ', ' + savingsCents(v.cost_saved_usd) : '') + ')</li>';
    }).join('');
    var catBreakdown = catRows ? '<p><strong>Measured breakdown by feature</strong></p><ul>' + catRows + '</ul>' : '';
    var basis = savingsRoutingBasis(data);
    var routingRow = routing30 > 0 ? '<p><strong>Estimated, model routing, ' + savingsCents(bandCents.routing / 100) + '</strong></p><ul><li>Model routing: ' + savingsCents(bandCents.routing / 100) + '. ' +
      esc(basis.lead) + ' Your current work priced at that mix, against what it actually cost.</li></ul>' : (mr.not_counted ? '<p>' + esc(mr.not_counted) + '</p>' : '');
    var allCents = bandCents.total;
    var missing = num(cov.ran_no_ledger_sessions);
    var coverage = num(cov.sessions) > 0 && num(cov.ran_sessions) > 0
      ? '<p>Token Optimizer ran in ' + count(cov.ran_sessions) + ' of your ' + savingsN(cov.sessions, 'session') + '.' +
        (missing > 0 ? ' ' + count(missing) + ' of them ' + (missing === 1 ? 'is' : 'are') + ' not in the ledger yet, so the total understates.' : '') + '</p>' : '';
    var setupDetail = '';
    if (trimLedger) {
      var valuedTrims = trims.filter(function(t) { return t.tier !== 'unattributed' && (num(t.cost_saved_usd) > 0 || num(t.projected_30d_usd) > 0); })
        .sort(function(a, b) { return num(b.projected_30d_usd) - num(a.projected_30d_usd); });
      var setupRows = setupCleanupGroups(sd).map(function(g) {
        return '<li><span>' + esc(g.label) + '<span class="st-sub">' + esc(g.sub) + '</span></span><span class="st-v">' + savingsCents(g.usd) + '</span></li>';
      }).join('');
      var opts = sd.attested_options || [];
      var formula = valuedTrims.map(function(t) {
        return '<li>' + esc(t.label || t.item || 'Setup cleanup') + ': ' + savingsN(num(t.tokens_per_call) * (t.step_measured ? num(t.step_share) : 1), 'token') + ' per call &times; ' + savingsN(t.requests, 'call') +
          (t.step_measured ? '; priced on main-thread calls since the trim' + (num(t.subagent_requests) + num(t.delegated_requests) > 0 ? ' and on ' + [[t.subagent_requests, 'subagent call'], [t.delegated_requests, 'delegated session call']].filter(p => num(p[0]) > 0).map(p => savingsN(p[0], p[1])).join(' and ') + ' that carried the shorter list' : '') + ', at the cache-read rate, or the cache-write rate where a call wrote the setup text' : ' since') + (num(t.projected_30d_usd) > 0 ? '. Estimated next 30 days at the recent rate: ' + (num(t.projected_30d_usd) < 1 ? '' : 'about ') + usd(t.projected_30d_usd) + '.' : '.') + '</li>';
      }).join('');
      if (setupRows) {
        setupDetail = '<p><strong>Setup cleanup, item by item</strong></p><ul class="st-rows">' + setupRows + '</ul>' +
          '<p>Trimming setup reduces repeated context on calls that load it. These amounts are already in the total.</p><ul>' + formula + '</ul>' +
          (opts.length ? '<p>Your figure can be one of these sizes, priced the same way:</p><ul>' + opts.map(function(o) {
            return '<li>' + savingsN(o.tokens_per_call, 'token') + ' per call: estimated ' + usd(o.projected_30d_usd) + ' per 30 days at the recent rate' + (o.chosen ? ' (shown)' : '') + '</li>';
          }).join('') + '</ul>' : '');
      }
    }
    var logged = measured.filter(function(r) { return !r.modeled; }), modeled = measured.filter(function(r) { return r.modeled; });
    var method = (mr.routing_enabled === false ? '<p>Routing off</p>' : '') + '<p><strong>Last ' + savingsN(days, 'day') + ', ' + (bandCents.cost ? 'saved ' : '') + savingsCents(allCents / 100 + bandCents.cost) + '</strong>: measured ' + savingsCents(cents(logged) / 100) +
        (modeled.length ? ', modeled ' + savingsCents(cents(modeled) / 100) : '') + ', estimated ' + savingsCents(cents(estimated) / 100) + (routing30 > 0 ? ', routing ' + savingsCents(bandCents.routing / 100) : '') + '.</p>' + savingsStays(allCents / 100 + bandCents.cost, bandCents.cost, allCents / 100, B.netted, B.earlyCost) +
      table('Measured, counted event by event', logged) +
      table('Modeled, repeat reads after logged removals', modeled) +
      catBreakdown +
      table('Estimated, sized by a documented method', estimated) +
      routingRow +
      setupDetail +
      (num((s.progressive_disclosure || {}).full_bash_fetches) > 0 ? '<p>Full command output fetched from the archive: ' + savingsN(s.progressive_disclosure.full_bash_fetches, 'output') + ', about ' + savingsTok(s.progressive_disclosure.full_bash_tokens) + '. This does not establish whether a command would otherwise have been re-run.</p>' : '') +
      (num((s.keepwarm_estimated || {}).manual_pings) ? '<p>Manual warm-ups from the Claude Code mod: ' + count(s.keepwarm_estimated.manual_pings) + '. Their cost is included in the estimated keep-warm net.</p>' : '') +
      (typeof leverMethodNotesHtml === 'function' ? leverMethodNotesHtml(s, num, savingsCents, savingsN) : ((num((s.cold_guard_estimated || {}).events) ? '<p>Cold-session guard: ' + savingsCents(s.cold_guard_estimated.cost_saved_usd) + ' (estimated, net of handover writes).</p>' : '') + (num((s.attachment_waste_estimated || {}).events) ? '<p>Attachment waste avoided: ' + savingsCents(s.attachment_waste_estimated.cost_saved_usd) + ' (' + savingsN(s.attachment_waste_estimated.events, 'event') + ').</p>' : '') + (num((s.task_boundary_restart_estimated || {}).events) ? '<p>Task-boundary clean restarts: ' + savingsCents(s.task_boundary_restart_estimated.cost_saved_usd) + ' (' + savingsN(s.task_boundary_restart_estimated.events, 'fresh start') + ', net of handover writes).</p>' : '') + (num((s.postcompact_restore_savings || {}).events) ? '<p>Lean post-compact restore: ' + savingsCents(s.postcompact_restore_savings.cost_saved_usd) + ' (' + savingsN(s.postcompact_restore_savings.events, 'restore') + ').</p>' : ''))) +
      (num((s.mod_compaction_actions || {}).events) + num(((s.by_category || {}).mod_clean || {}).events) + num(((s.by_category || {}).mod_clean_first || {}).events) ? '<p>Clean-up from the Claude Code mod: ' + savingsN(num((s.mod_compaction_actions || {}).events) || (num(((s.by_category || {}).mod_clean || {}).events) + num(((s.by_category || {}).mod_clean_first || {}).events)), 'action') + '. Compaction cost is deducted; later reads are counted through the next compaction, with one observed cache rebuild for clean-up first' + (num((s.mod_compaction_actions || {}).unpriced_events) ? '; ' + savingsN(s.mod_compaction_actions.unpriced_events, 'action is', 'actions are') + ' not yet priced' : '') + '.</p>' : '') +
      (num((s.mod_fresh_estimated || {}).events) ? '<p>Start fresh from the Claude Code mod: ' + savingsN(s.mod_fresh_estimated.events, 'action') + '. Estimated continuation value (old context less a rough handoff estimate; persistent setup may remain; median of comparable earlier sessions, capped at 10 turns): ' + (num(s.mod_fresh_estimated.unpriced_events) === num(s.mod_fresh_estimated.events) ? 'not yet available' : usd(s.mod_fresh_estimated.cost_saved_usd || 0)) + (num((as.estimates_usd || {}).mod_fresh_estimated) === 0 && num(s.mod_fresh_estimated.cost_saved_usd) > 0 ? ', shown separately to avoid overlap with handovers' : '') + (num(s.mod_fresh_estimated.unpriced_events) ? '; some actions need more history' : '') + '.</p>' : '') +
      (archive ? '<p>Tool archive, net of re-expands: ' + usd(archive.cost_saved_usd) + ' once, before repeat-reads.</p>' : '') +
      (builtinGrep && num(builtinGrep.tokens_saved) > 0 ? '<p>' + esc(builtinGrep.label || 'Built-in Grep compression') + ': ' + savingsTok(builtinGrep.tokens_saved) + ' (' + usd(builtinGrep.cost_saved_usd) + ') across ' + savingsN(builtinGrep.events, 'call') + ', before repeat-reads.</p>' : '') +
      (builtinGlob && num(builtinGlob.tokens_saved) > 0 ? '<p>' + esc(builtinGlob.label || 'Built-in Glob compression') + ': ' + savingsTok(builtinGlob.tokens_saved) + ' (' + usd(builtinGlob.cost_saved_usd) + ') across ' + savingsN(builtinGlob.events, 'call') + ', before repeat-reads.</p>' : '') +
      (bigRead && num(bigRead.events) > 0 ? '<p>' + esc(bigReadLabel) + ': ' + count(bigRead.events) + ' preview' + (num(bigRead.events) === 1 ? '' : 's') + ', ' + savingsTok(bigRead.tokens_saved) + ' (' + usd(bigRead.cost_saved_usd) + ' once, before repeat-reads).</p>' : '') +
      (bashExpand ? '<p>Bash compression, net of re-expands: ' + usd(bashNet) + ' once, before repeat-reads.</p>' : '') +
      (num((as.estimates_usd || {}).expand_overhead) ? '<p>Estimated expand-command overhead: ' + usd(Math.abs(as.estimates_usd.expand_overhead)) + '.</p>' : '') +
      (num((as.estimates_usd || {}).handover_rerun) > 0 ? '<p>Continuity handovers, ' + usd(as.estimates_usd.handover_rerun) + ' (estimated): sessions resumed from a saved checkpoint re-read fewer stale files than sessions that started cold, and that gap is counted here.</p>' : '') +
      (totalTok > 0 ? '<p>The ' + tok(totalTok) + (totalTok == 1 ? ' token' : ' tokens') + ' kept out of context are measured and estimated' + (num(th.reload_avoided_tokens) > 0 ? ': ' + tok(th.reload_avoided_tokens) + ' of them are estimated reloads avoided' : '') +
        (B.modeledTok > 0 ? '; ' + tok(B.modeledTok) + ' are modeled re-reads' : '') + (B.unpricedTok > 0 ? '; ' + tok(B.unpricedTok) + ' have no price yet' : '') + '.</p>' : '') +
      '<p>Measured rows come from the ledger: each removal and the cache rate the next call would have paid. Modeled rows price every later turn that would have re-read it, up to the session&rsquo;s next compaction.</p>' +
      (s.token_type_breakdown && Object.keys(s.token_type_breakdown).length ? '<p>Token types cover only ledger events with recorded turn classes. Repeat reads are modeled as cache reads except for detected cache rebuilds; write totals include detected rebuilds and initial removals recorded at a write rate. Unclassified tokens are excluded.</p>' : '') +
      savingsPerSessionHtml(ps, overhead) +
      (incomplete ? '<p>Priced subtotal only. Some costs or credits are unknown.</p>' : '') +
      coverage +
      (carry.available && num(carry.carry_cost_usd) > 0 ? '<p>Diagnostic, not counted' + ': the older target-session proxy suggested ' +
        savingsTok(carry.carry_tokens) + ', about ' + usd(carry.carry_cost_usd) + '. That proxy stays out of totals; receiver-linked estimates are counted separately.</p>' : '') +
      '<p>API rates value this usage. Subscription capacity is measured separately. Opportunity is never part of this total.</p>';
    var SIh = savingsSinceInstall(data);
    // While an upgrade re-reads older sessions the totals are partial: say so
    // on each number it affects, with how many sessions are left.
    var aiP = ((s.since_install || {}).all_in) || {};
    var costsLeft = as.costs_pending === true, upgrading = cp.remeasuring === true || mr.evidence === 'pending' || (aiP.remeasuring === true && aiP.costs_pending !== true) || aiP.routing_pending === true;
    var soFar30 = cp.remeasuring === true || mr.evidence === 'pending' || costsLeft;
    var soFarAll = aiP.remeasuring === true || aiP.routing_pending === true;
    var left = Math.max(num(cp.remeasuring_sessions), num(aiP.remeasuring_sessions), num(aiP.routing_pending_sessions), num(as.costs_pending_sessions), mr.evidence === 'pending' ? num(mr.pending_sessions) : 0);
    var soFar = function(on) { return on ? ', so far' : ''; };
    // Hover cards on the three hero numbers: what the number is made of and
    // what to do about it. Opens on hover and focus, toggles on tap.
    function tipCard(id, title, lines) {
      return '<span class="st-tipcard" role="tooltip" id="' + id + '">' +
        '<span class="st-tipcard__t">' + esc(title) + '</span>' +
        lines.map(function(l) {
          return '<span class="st-tipcard__l' + (l.note ? ' st-tipcard__note' : '') + '">' + l.html + '</span>';
        }).join('') + '</span>';
    }
    var whole = savingsAllocate([totalUsd, routing30], 1);
    function part(v, i) { return usd(Math.abs(bigTotal) < 1 ? v : whole[i] || v); }
    var ownCost = bandCents.cost, tipTotalLines = [{ html: ownCost ? 'Saved ' + savingsCents(bandCents.total / 100 + ownCost) + ', own costs ' + savingsCents(ownCost) + ', what stays ' + savingsCents(bandCents.total / 100) : 'Measured and estimated savings ' + part(totalUsd, 0) }];
    if (num(as.reread_usd) > 0) tipTotalLines.push({ html: 'Of which re-reads avoided ' + usd(as.reread_usd) });
    if (routing30 !== 0) tipTotalLines.push({ html: 'Model routing (estimate) ' + part(routing30, 1) });
    tipTotalLines.push({ html: 'At API prices. Costs are already taken off the total. Subscription limits use a separate meter.', note: true });
    if (num(mr.potential_cost_usd) > 0) {
      var tipTarget = /sonnet/i.test(String(mr.target_model || '')) ? 'Sonnet' : /haiku/i.test(String(mr.target_model || '')) ? 'Haiku' : 'a lighter model';
      tipTotalLines.push({ html: 'Want more: route routine work to ' + tipTarget + ', about ' + usd(mr.potential_cost_usd) + ' more per ' + savingsN(days, 'day') + '.' });
    }
    var tipTokLines = [{ html: 'Costs are already taken off the total.', note: true }], tipTokParts = [];
    if (num(th.reread_tokens) > 0) tipTokParts.push(tok(th.reread_tokens) + ' re-reads avoided');
    var tipRemoved = has(th.context_removed_tokens) ? num(th.context_removed_tokens) + num(th.output_not_generated_tokens) : num(th.removed_tokens);
    if (tipRemoved > 0) tipTokParts.push(tok(tipRemoved) + ' removed from context');
    if (num(th.reload_avoided_tokens) > 0) tipTokParts.push(tok(th.reload_avoided_tokens) + ' not reloaded after compaction');
    if (tipTokParts.length) tipTokLines.push({ html: 'Mostly from: ' + tipTokParts.join(', ') + '.' });
    var tipSinceLines = !SIh ? [] : [['Measured: ', SIh.measured], ['Estimated: ', SIh.estimated], ['Model routing (estimate): ', SIh.routing]].filter(function(l) { return l[1] !== 0; }).map(function(l) { return { html: l[0] + usd(l[1]) }; });
    var hasDailyClose = Object.prototype.hasOwnProperty.call(s, 'overall_headline');
    if (SIh && SIh.all < 0) overall = { usd: SIh.all };
    var oldSince = !hasDailyClose && SIh && SIh.all > 0
      ? '<div class="st-mega__item"><button type="button" class="st-mega st-mega--usd st-tip" aria-describedby="st-tip-since">' + usd(SIh.all) + '</button>' +
        tipCard('st-tip-since', 'Since ' + esc(SIh.date || 'install'), tipSinceLines) + '<span class="st-mega__unit">saved since you installed' + soFar(soFarAll) + '</span></div>' : '';
    var shown30 = ownCost ? savingsCents(bandCents.total / 100) : usd(bigTotal), span30 = savingsN(days, 'day') + (hasDailyClose || ownCost ? ' (moves as days roll off)' : '') + soFar(soFar30);
    var tip30 = '<button type="button" class="st-mega st-mega--usd st-tip" aria-describedby="st-tip-total">' + shown30 + '</button>' + tipCard('st-tip-total', 'What makes up ' + shown30, tipTotalLines);
    var rolling = ownCost ? savingsThree((incomplete ? 'Priced subtotal, last ' : 'Last ') + span30, bandCents.total / 100 + ownCost, ownCost, bandCents.routing / 100, tip30, B.earlyCost) :
      '<div class="st-mega__item">' + tip30 + '<span class="st-mega__unit">' + (incomplete ? 'Priced subtotal, last ' : hasDailyClose ? 'Last ' : 'saved in the last ') + span30 + '</span></div>';
    var tokenLabel = (totalTok == 1 ? 'token' : 'tokens') + ' kept out of context in ';
    var capacity = !incomplete && bigTotal >= 0 && !(SIh && SIh.all < 0) && s.capacity_gain && !savingsUnitsDisagree(s) && !(typeof weeklyLimitShown === 'function' && weeklyLimitShown(data)) ? savingsCapacityMega(s.capacity_gain) : '';
    out += '<div class="card st-hero">' +
      '<h2 class="st-h">' + 'What Token Optimizer saved' + (capacity && s.capacity_gain.kind === 'before_after' ? ', and how your capacity changed' : '') + '</h2>' +
      '<div class="st-mega__row st-mega__row--hero' + (capacity && totalTok > 0 && (overall || oldSince) ? ' st-mega__row--quad' : '') + '">' +
        (overall ? savingsOverallAmount(overall, soFar(soFarAll), data) + rolling : (has(mr.routing_enabled) ? oldSince + rolling : rolling + oldSince)) +
        (totalTok !== 0 ? '<div class="st-mega__item"><button type="button" class="st-mega st-mega--tok st-tip" aria-describedby="st-tip-tokens">' + tok(totalTok) + '</button>' +
          tipCard('st-tip-tokens', tok(totalTok) + (totalTok == 1 ? ' token' : ' tokens') + ' kept out of context', tipTokLines) +
          '<span class="st-mega__unit">' + tokenLabel + savingsN(days, 'day') + soFar(cp.remeasuring === true || costsLeft) + '</span></div>' : '') +
        capacity +
      '</div>' +
      (capacity ? savingsCapacityNote(s.capacity_gain) : '') +
      (soFar30 || soFarAll ? '<p class="st-lead st-progress">' + (upgrading ? 'Updating your history after an upgrade' : as.proofs_pending === true ? 'Still checking older sessions' : 'Still counting what Token Optimizer itself added to your sessions') + (left > 0 ? ' (' + count(left) + ' session' + (left === 1 ? '' : 's') + ' left)' : '') + '. ' + (upgrading ? 'These totals are in progress and will change when it finishes.' : 'These totals can still go up or down.') + '</p>' : '') +
      f.fold('How this is calculated', method + (SIh && SIh.all > 0 ? savingsSinceInstallBody(data, SIh) : '') + savingsCountedSplit(s)) +
      '</div>';
  }

  // ---- 1b. Transformation and limits: both big, both with their method in a fold ----
  out += savingsTransformationHtml(data);
  out += savingsLimitsHtml(data);

  // ---- 1c. Still on the table: opportunity, never part of a savings total ----
  out += savingsOnTableHtml(data, extras);

  // ---- 2. The re-read card ----
  var cards = [];
  var removedOnce = num(cp.removed_tokens), rereads = num(cp.reread_tokens);
  if (removedOnce > 0 && rereads > 0) {
    var carryN = rereads / removedOnce;
    // The hover's figure also holds removals with no usable transcript and search estimates; this card cannot follow those.
    var allRemoved = has(th.context_removed_tokens) ? num(th.context_removed_tokens) + num(th.output_not_generated_tokens) : 0;
    var removedLabel = !(allRemoved > 0) || tok(allRemoved) === tok(removedOnce) ? '' :
      allRemoved > removedOnce ? ' (the part of the ' + tok(allRemoved) + ' removed whose later turns could be counted)' : ' (removals whose later turns could be counted)';
    cards.push('<div class="card st-card st-reread">' +
      '<h2 class="st-h">' + (as.reread_available !== false && has(as.reread_usd) && num(as.reread_usd) > 0 && bigTotal > 0 ? usd(as.reread_usd) + ' of your ' + usd(bigTotal + bandCents.cost) + (bandCents.cost ? ' saved' : '') + ' came from re-reads avoided' : 'Removed once, saved on every later turn') + '</h2>' +
      '<div class="st-reread__body"><p class="st-mega__item st-mega__item--card"><span class="st-mega st-mega--tok st-mega--card">' + Math.round(carryN) + '&times;</span><span class="st-mega__unit">each token removed was not re-read ' + savingsN(carryN, 'time') + '</span></p>' +
      '<p class="st-lead">Removing <strong>' + savingsTok(removedOnce) + '</strong> once' + removedLabel + ' kept <strong>' + savingsTok(rereads) + '</strong> from being re-sent on later turns' +
        (num(cp.reread_usd) > 0 ? '. Worth ' + usd(cp.reread_usd) + ' at API prices.' : '.') + '</p></div>' +
      '</div>');
  }
  if (cards.length) out += '<div class="st-grid">' + cards.join('') + '</div>';
  out += (typeof leverSavingsHtml === 'function' ? leverSavingsHtml(data) : '');
  out += savingsCostTrendHtml(s.cost_per_message_trend);

  return out ? '<section class="st" aria-label="What Token Optimizer saved">' + out + '</section>' : '';
}

// Capacity gain: how much more work the same budget now covers (pilot-report's lead number).
// Units the headline does not use: one plain sentence per card, normal text size.
var SAVINGS_UNIT = { message: 'message', api_call: 'API call', output_token: 'output token' };
function savingsOtherUnits(list) {
  var parts = (Array.isArray(list) ? list : []).map(function(o) {
    var v = Math.round(Number(o && o.capacity_pct)), name = SAVINGS_UNIT[o && o.unit];
    if (name && o.missing) return 'per ' + name + ' was not recorded in both periods';
    if (!name || !isFinite(v)) return '';
    return (v > 0 ? v + '% more work' : v < 0 ? 'no gain' : 'no change') + ' per ' + name +
      (o.partial ? ' (some days have no call counts)' : '');
  }).filter(Boolean);
  return parts.length ? '<p class="st-lead">Counted another way: ' + parts.join(', ') + '.</p>' : '';
}
function savingsCapacityMega(cg) {
  var pct = cg && Math.round(Number(cg.pct));
  if (!(pct > 0)) return '';
  var days = Number(cg.window_days) || 30;
  // A before/after figure is neutral and says its range is not measured; only counted savings are colored.
  var ba = cg.kind === 'before_after';
  return '<div class="st-mega__item"><span class="st-mega' + (ba ? '' : ' st-mega--usd') + '">+' + pct + '%</span>' +
    '<span class="st-mega__unit">more work from the same budget' + (ba ? ', range not measured' : '') + ', last ' + savingsN(days, 'day') + '</span>' +
    '</div>';
}
// The capacity cell holds the number only, so the hero cells stay the same height;
// its explanation and the other units sit in full-width lines under the row.
function savingsCapacityNote(cg) {
  if (!cg || cg.kind !== 'before_after' || !(Math.round(Number(cg.pct)) > 0)) return '';
  return '<p class="st-lead">' + (SAVINGS_UNIT[cg.unit] ? 'Cost per ' + SAVINGS_UNIT[cg.unit] + ' vs ' : 'Compared with ') +
      esc(String(cg.basis || 'your earliest month')) +
      '. This is a difference between two periods, not attributed to Token Optimizer.' +
      (cg.itemized_pct > 0 ? ' Token Optimizer itemizes +' + Math.round(cg.itemized_pct) + '% on its own (measured, estimated and routing).' : '') + '</p>' + savingsOtherUnits(cg.other_units);
}

function savingsOverallAmount(overall, soFar, data) {
  var SI = savingsSinceInstall(data) || {}, again = ((data.savings.since_install || {}).all_in || {}).routing_pending && overall.usd - (SI.all || 0) > 1;
  return '<div class="st-mega__item"><span class="st-mega st-mega--usd">' + savingsStoryFmt().usd(overall.usd) + '</span><span class="st-mega__unit">saved since you installed' + (soFar || '') + '</span>' + (again ? '<span class="st-sub">This can include an estimate that is being counted again.</span>' : savingsGuess(overall.usd, SI.routing)) + (overall.rechecking ? '<p class="st-sub">Rechecking an earlier savings figure.</p>' : '') + '</div>';
}
// How much of a saved amount is the estimate for cheaper models, in words beside the number.
function savingsGuess(saved, routing) {
  return !(routing > 0) ? '' : '<span class="st-sub">' + (routing > saved / 2 ? 'Mostly' : 'Partly') + ' an estimate: about ' + savingsStoryFmt().usd(routing) + ' from cheaper models.</span>';
}
// The latest correction of the headline, with its reason: in the fold, never beside the number.
function savingsCorrectionNote(change) {
  return !change ? '' : '<p>' + esc(savingsReason(change).replace(/\.$/, '') + ' (' + savingsStoryFmt().day(change.date) + ', ' + savingsCents(Math.abs(change.delta_usd)) + (change.delta_usd < 0 ? ' lower' : ' higher') + ').') + '</p>';
}
function savingsCountedSplit(savings) {
  var counted = savings.counted_headline, note = savingsCorrectionNote((savings.overall_headline || {}).last_correction);
  if (!counted || !counted.since) return note;
  var date = new Date(counted.since + 'T00:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
  return note + '<p>Counted since ' + esc(date) + ' ' + savingsCents(counted.usd) + ' in context removals and repeat reads.' +
    (counted.last_correction ? ' ' + esc(savingsReason(counted.last_correction)) : '') + '</p>';
}

function savingsOverallFallback(data) {
  var s = data.savings || {}, overall = s.overall_headline, f = savingsStoryFmt();
  if (!overall) return '';
  var si = savingsSinceInstall(data), action = s.action_savings || {};
  return '<div class="card st-hero">' + savingsOverallAmount(overall, '', data) +
    '<div class="st-mega__item st-mega__item--card"><span class="st-mega st-mega--usd">' +
    f.usd(f.num(action.total_usd) + Math.max(0, f.num(action.routing_usd))) + '</span><span class="st-mega__unit">Last ' +
    savingsN(Number(s.period_days) || 30, 'day') + ' (moves as days roll off)</span></div>' +
    f.fold('How this is calculated', (si ? savingsSinceInstallBody(data, si) : '') + savingsCountedSplit(s)) + '</div>';
}

function savingsLimitsLifetime(data) {
  var headline = ((data.savings || {}).overall_headline || {}).display;
  return headline ? '<p class="st-sub">' + esc(String(headline.long).split('. ')[0]) + '</p>' : '';
}

// "Apr to Jul" (years added when they differ or are needed), or ''.
function savingsMonthRange(period, joiner) {
  period = period || {};
  if (!(/^\d{4}-\d{2}$/.test(period.start || '') && /^\d{4}-\d{2}$/.test(period.end || ''))) return '';
  function m(v) { return new Date(v + '-01T00:00:00').toLocaleDateString('en-US', { month: 'short' }); }
  var sameYear = period.start.slice(0, 4) === period.end.slice(0, 4);
  return m(period.start) + (sameYear ? '' : ' ' + period.start.slice(0, 4)) + (joiner || ' to ') + m(period.end) + (sameYear ? '' : ' ' + period.end.slice(0, 4));
}

// Exact dollars and cents, for the folds.
function savingsCents(v) {
  v = savingsStoryFmt().num(v);
  return '$' + Math.max(0, v).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function savingsThree(title, saved, cost, routing, tip, early) {
  function fig(html, label, sub) { return '<div class="st-mega__item">' + html + '<span class="st-mega__unit">' + label + '</span>' + (sub || '') + '</div>'; }
  return '<div class="st-three"><p class="st-mega__unit">' + title + '</p><div class="st-three__row">' + fig('<span class="st-mega st-mega--usd">' + savingsCents(saved) + '</span>', 'saved', savingsGuess(saved, routing)) +
    fig('<span class="st-mega">' + savingsCents(cost) + '</span>', 'own costs', '<span class="st-sub">' + (!early ? 'Notes and fetching back shortened results.' : cost - early < 0.005 ? 'Earlier auto-compact.' : 'Notes, fetching back shortened results and earlier auto-compact.') + '</span>') + fig(tip, 'stays') + '</div></div>';
}
function savingsStays(saved, cost, stays, netted, early) {
  function line(label, v, tag) { return '<li><span><' + tag + '>' + label + '</' + tag + '></span><span class="st-v"><' + tag + '>' + savingsCents(v) + '</' + tag + '></span></li>'; }
  return !(cost >= 0.005) ? '' : '<ul class="st-rows st-stays">' + line('Saved', saved, 'strong') + (early && cost - early < 0.005 ? '' : line('Own costs: notes and fetching back shortened results' + (netted ? ', beyond the estimated savings' : ''), cost - (early || 0), 'span')) + (early ? line('Earlier auto-compact, extra cost', early, 'span') : '') + line('What stays', stays, 'strong') + '</ul>';
}
// The since-install lines, then why the headline is above them. It has only part of the costs taken off: never add them back to it.
function savingsEarlierCounts(s, SI) {
  var o = s.overall_headline, ai = (s.since_install || {}).all_in || {}, gap = o ? savingsStoryFmt().num(o.usd) - SI.all : 0;
  return SI.all < 0 ? '' : savingsStays(SI.all + SI.cost, SI.cost, SI.all, !ai.estimates_usd, SI.earlyCost) + (gap > 1 ? '<p>' + savingsCents(gap) + ' more comes from earlier' +
    (o.rechecking || ai.remeasuring || ai.routing_pending ? ' counts. They are being checked again.' : ', less strict counts that the lines above no longer include.') + '</p>' : '');
}
// Since-install fold: the measured / estimated / routing split and its baseline.
function savingsSinceInstallBody(data, SI) {
  var f = savingsStoryFmt(), num = f.num, has = f.has, usd = f.usd, pct = f.pct, esc_ = esc;
  var s = (data && data.savings) || {};
  var ai = ((s.since_install || {}).all_in) || {};
  var mr = s.model_routing || {};
  var fleet = (s.session_effect || {}).fleet || {};
  var ledgerShare = has(fleet.cost_share_net) ? num(fleet.cost_share_net) : (has(fleet.cost_share) ? num(fleet.cost_share) : null);
  var basis = savingsRoutingBasis(data);
  var period = savingsMonthRange(ai.routing_majority_period, ' to ');
  var since = SI.date ? esc_(SI.date) : 'install';
  var overall = s.overall_headline;
  var updated = overall && Math.abs(overall.usd - SI.all) >= 0.005;
  var split = '<p><strong>' + (updated ? 'Latest breakdown since ' : 'Since ') + since +
    (updated ? '' : ', ' + savingsCents(SI.all)) + '</strong></p><ul>' +
    (SI.measured !== 0 ? '<li>Measured: ' + savingsCents(SI.measured) + '. Context removed, cheaper cache writes and re-reads avoided, counted event by event.</li>' : '') +
    (SI.early || SI.earlyCost ? '<li>Earlier auto-compact, estimated: ' + savingsCents(SI.early) + '.</li>' : '') + (SI.rest !== 0 ? (overall ? '<li>Estimated (can move) ' : '<li>Estimated: ') + savingsCents(SI.rest) + '. Setup cleanup from archives, handovers and other documented estimates.</li>' : '') +
    (SI.routing !== 0 ? '<li>Model routing, estimated: ' + savingsCents(SI.routing) + '. ' + esc_(basis.lead) + (period ? ' Most of it from ' + esc_(period) + '.' : '') + '</li>' : '') +
    (mr.routing_enabled === false ? '<li>Routing off</li>' : '') + '</ul>';
  var alt = SI.routing > 0 && basis.kind === 'stated' && has(ai.routing_measured_baseline_opus_share) && has(ai.routing_measured_baseline_realized_cost_usd)
    ? '<p>Using the measured starting mix (' + (num(ai.routing_measured_baseline_opus_share) * 100).toFixed(2) + '% Opus), the routing estimate is ' + usd(ai.routing_measured_baseline_realized_cost_usd) + '.</p>' : '';
  return split + savingsEarlierCounts(s, SI) +
    (s.routing_window_note ? '<p>Less routing since install than in the last ' + savingsN(s.period_days || 30, 'day') + ': ' + esc_(s.routing_window_note) + '.</p>' : '') +
    '<p>Providers do not publish how they weight models and cache reads inside a limit; API price is the closest public stand-in, so this is room inside your limits, not a refund.</p>' +
    alt +
    (SI.excluded ? '<p>Excluded since install: unverified lean-resume proxy ' + (has(SI.excluded.lean_resumes) ? usd(SI.excluded.lean_resumes) : 'not priced') + ', and verbosity ' + (has(SI.excluded.verbosity) ? usd(SI.excluded.verbosity) : 'not priced') + '.</p>' : '<p>Unverified lean-resume and verbosity estimates are excluded.</p>') +
    (ledgerShare != null ? '<p>Counted ledger alone, as a share of the API-rate cost of the sessions where Token Optimizer ran: ' + pct(ledgerShare) + '.</p>' : '');
}
// Which baseline the since-install routing estimate compares against:
// 'stated' (the user's own pre-TO share) or 'measured' (the mix Token
// Optimizer recorded at install). Older payloads only carried a stated one.
function savingsRoutingBasis(data) {
  var f = savingsStoryFmt(), has = f.has, num = f.num;
  var s = (data && data.savings) || {};
  var ai = ((s.since_install || {}).all_in) || {};
  var mr = s.model_routing || {};
  var src = ai.routing_baseline_source || mr.baseline_source;
  var kind = (src === 'measured_at_install' || src === 'snapshot' || src === 'history') ? 'measured' : 'stated';
  var share = has(ai.routing_baseline_opus_share) ? num(ai.routing_baseline_opus_share) : (has(mr.baseline_opus_share) ? num(mr.baseline_opus_share) : null);
  var pct = share != null ? Math.round(share * 100) + '%' : '';
  // Newer payloads say where the baseline came from and whether Token
  // Optimizer was already running in it; that sentence replaces the fixed one.
  var prov = ai.routing_baseline_provenance || mr.baseline_provenance;
  if (prov && prov.lead && prov.ledger) return { kind: prov.kind === 'stated' ? 'stated' : 'measured', pct: pct, lead: String(prov.lead), ledger: String(prov.ledger) };
  return {
    kind: kind, pct: pct,
    lead: kind === 'measured'
      ? 'Compared with the model mix Token Optimizer recorded when you installed' + (pct ? ' (' + pct + ' Opus)' : '') + '.'
      : 'At your stated ' + (pct ? pct + ' ' : '') + 'Opus baseline.',
    ledger: kind === 'measured'
      ? 'Estimated routing, against the model mix recorded at install' + (pct ? ' (' + pct + ' Opus)' : '')
      : 'Estimated routing, at your stated ' + (pct ? pct + ' ' : '') + 'Opus baseline'
  };
}

// No baseline yet: one line saying how far along it is, so the missing
// before-and-after card is explained. Nothing for any other state.
function savingsBaselineProgressHtml(ba) {
  var f = savingsStoryFmt(), num = f.num, has = f.has, count = f.count;
  var b = ba && ba.reason === 'insufficient_history' ? ba.baseline_building : null;
  if (!b || typeof b !== 'object' || b.ready === true || !has(b.sessions_in_window) || !(num(b.sessions_needed) > 0)) return '';
  var got = Math.max(0, num(b.sessions_in_window)), need = num(b.sessions_needed), left = Math.max(0, num(b.days_left));
  var span = num(b.early_window_days) > 0 ? num(b.early_window_days) : 30;
  var line;
  if (left > 0) {
    line = 'Building your baseline: ' + count(Math.min(got, need)) + ' of ' + count(need) + (need == 1 ? ' session' : ' sessions') + ', ' + count(left) + ' day' + (left === 1 ? '' : 's') + ' left. ' +
      'Your before-and-after comparison appears here when it is ready.';
  } else if (got < need) {
    line = 'Your first ' + savingsN(span, 'day') + ' on record had ' + count(got) + ' session' + (got === 1 ? '' : 's') + '. A stable baseline needs ' + count(need) + ', so the before-and-after comparison is not shown. Everything above is still counted.';
  } else {
    return '';
  }
  return '<div class="card st-card st-baseline-progress"><h2 class="st-h">What the same work used to cost</h2><p class="st-lead">' + line + '</p></div>';
}

// The two work units disagree (opposite directions, or more than 10% apart), or
// only one has complete coverage: the before/after is said in words. No amount,
// no color, no claim about the budget.
function savingsUnitsDisagree(savings) {
  var st = ((savings || {}).before_after || {}).transformation_state;
  return st === 'methods_disagree' || st === 'insufficient_coverage';
}
function savingsDisagreeHtml(data) {
  var f = savingsStoryFmt();
  var ba = ((data && data.savings) || {}).before_after || {}, wp = ba.session_weight_pool || {};
  function words(name, change) {
    var p = Math.round(change * 100);
    return 'cost per ' + name + ' is ' + (p ? Math.abs(p) + '% ' + (p < 0 ? 'lower' : 'higher') : 'unchanged');
  }
  var before = Number(wp.before_cost_per_unit), after = Number(wp.after_cost_per_unit), unit = wp.work_unit, parts = [];
  if (SAVINGS_UNIT[unit] && before > 0 && after > 0) parts.push(words(SAVINGS_UNIT[unit], after / before - 1));
  var since = String((ba.baseline_provenance || {}).lead || 'compared with your earliest tracked month.')
    .replace(/(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})/g, function(m, a, b) { return f.day(a) + ' to ' + f.day(b); })
    .replace(/^compared with /i, '').replace(/\.$/, '').replace(/^your own baseline from /i, '');
  if (parts.length) parts[0] += ' than ' + (/^before /i.test(since) ? '' : 'in ') + since;
  if (parts.length && /unchanged than/.test(parts[0])) parts[0] = parts[0].replace('unchanged than', 'unchanged from');
  // A unit the sentence states is not listed again below; the rest of the list stays.
  var rest = (wp.other_units || []).filter(function(o) {
    var cap = Number(o && o.capacity_pct);
    if (!o || o.missing || (o.unit !== 'api_call' && o.unit !== 'message') || o.unit === unit || !(cap > -100)) return true;
    parts.push(words(SAVINGS_UNIT[o.unit], 1 / (1 + cap / 100) - 1) + (o.partial ? ' (some days have no call counts)' : ''));
    return false;
  });
  var line = parts.join(', ');
  var fallback = ba.transformation_state === 'insufficient_coverage'
    ? 'Only one way of counting work has complete coverage, so there is nothing to check it against.'
    : 'Your two ways of counting work do not agree.';
  line = line ? line.charAt(0).toUpperCase() + line.slice(1) + '.' : fallback;
  return '<div class="card st-card st-transform"><h2 class="st-h">What the same work used to cost</h2>' +
    '<p class="st-unsure">Can&rsquo;t tell yet whether your budget goes further.</p>' +
    '<p class="st-lead">' + esc(line) + ' This is a difference between two periods, not attributed to Token Optimizer.</p>' +
    savingsOtherUnits(rest) +
    '</div>';
}

// Transformation: what this month would cost at the baseline's cost per unit,
// the user's own baseline from before install. Hidden unless the payload says ok.
function savingsTransformationHtml(data) {
  var f = savingsStoryFmt(), num = f.num, has = f.has, usd = f.usd;
  var ba = ((data && data.savings) || {}).before_after || {};
  if (savingsUnitsDisagree((data || {}).savings)) return savingsDisagreeHtml(data);
  if (ba.transformation_state !== 'ok' || !(num(ba.monthly_savings_usd) > 0)) return savingsBaselineProgressHtml(ba);
  var share = has(ba.transformation_pct) && num(ba.transformation_pct) > 0 ? Math.round(num(ba.transformation_pct) * 100) : 0;
  // Where the "before" came from. Older payloads carry no provenance and keep the fixed sentence.
  var prov = ba.baseline_provenance || {};
  // Friendly dates inside the provenance sentence: "(2026-03-17 to 2026-04-16)"
  // becomes "(Mar 17 to Apr 16)".
  var leadSrc = String(prov.lead || 'compared with your earliest tracked month.');
  var friendlyLead = leadSrc.replace(/(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})/g, function(m, a, b) {
    return f.day(a) + ' to ' + f.day(b);
  });
  var desc = friendlyLead.replace(/^compared with /i, '').replace(/\.$/, '').replace(/^your own baseline from /i, '');
  var lead = 'Range not measured: this month&rsquo;s work would have cost ' + usd(ba.monthly_savings_usd) + ' more at what each ' + (SAVINGS_UNIT[(ba.session_weight_pool || {}).work_unit] || 'request') + ' cost you ' +
    (/^before /i.test(desc) ? '' : 'in ') + esc(desc) + (share > 0 ? '. That is ' + share + '% less, a difference between two periods that is not attributed to Token Optimizer.' : '. It is not attributed to Token Optimizer.');
  // A work-normalized figure prices both periods at one fixed rate card, so its
  // "now" side is not the user's spend: name the card and show the exact-card cost.
  var wp = ba.session_weight_pool || {}, fr = wp.flat_rates || null;
  var fixed = fr && has(fr.input) && has(fr.output) && has(fr.cache_read) && has(fr.cache_write);
  var own = fixed && wp.price_basis === 'own_prices';
  var reference = wp.price_basis === 'current_model_reference';
  var rate = function(v) { return '$' + Number(num(v).toFixed(2)); };
  var method = '<ul><li>' + (prov.versus_label ? esc(prov.versus_label) : 'At your baseline\u2019s cost') + (reference ? ', at the same current model-family price card' : own ? ', at your current prices' : fixed ? ', at the fixed price card' : '') + ': ' + savingsCents(ba.counterfactual_monthly_usd) + ' a month</li>' +
    '<li>' + (reference ? 'This period, at the same current model-family price card' : own ? 'This period, at your current prices' : fixed ? 'This period, at the same fixed price card' : 'What you actually spent') + ': ' + savingsCents(ba.actual_monthly_usd) + ' a month</li>' +
    '<li>Difference: ' + savingsCents(ba.monthly_savings_usd) + ' a month</li></ul>' +
    (reference ? '<p>Both sides are priced at today\'s reference card for the model family that ran each token, so a newer generation inside the same family cannot count as a saving or a loss. Routing between families still counts because it changes what the same work costs.</p>'
    : own ? '<p>Both sides are priced at your own current prices (per million tokens: ' + rate(fr.input) + ' input, ' + rate(fr.output) + ' output, ' + rate(fr.cache_read) + ' cache read, ' + rate(fr.cache_write) + ' cache write, averaged over the models you ran this period), so a price change between the two periods cannot count as a saving.</p>'
    : fixed ? '<p>Both sides are priced at one fixed card (per million tokens: $' + num(fr.input) + ' input, $' + num(fr.output) + ' output, $' + num(fr.cache_read) + ' cache read, $' + num(fr.cache_write) + ' cache write), so a price change between the two periods cannot count as a saving. These are dollars at that card, not your bill.' +
      (num(wp.engine_priced_actual_usd) > 0 ? ' At the prices of the models you actually used, this period comes to ' + savingsCents(wp.engine_priced_actual_usd) + ' at API rates.' : '') + '</p>' : '') +
    (prov.note ? '<p>' + esc(prov.note) + '</p>' : '') +
    (ba.before_mix_label ? '<p>' + (prov.mix_note ? 'Baseline model mix: ' + esc(ba.before_mix_label) + ', ' + esc(prov.mix_note) : 'Baseline mix before you installed: ' + esc(ba.before_mix_label)) + '. Now: ' + esc(ba.after_mix_label || 'your current mix') + '.</p>' : '') +
    (ba.breakdown_caveat ? '<p>' + esc(ba.breakdown_caveat) + '</p>' : '');
  return '<div class="card st-card st-transform">' +
    '<h2 class="st-h">What the same work used to cost</h2>' +
    '<p class="st-mega__item st-mega__item--card"><span class="st-mega st-mega--card">' + usd(ba.monthly_savings_usd) + '<span class="st-mega__per"> a month</span></span>' +
      '</p><p class="st-lead">' + lead + '</p>' + savingsOtherUnits(((data.savings || {}).capacity_gain || {}).other_units) +
    f.fold('How this is calculated', method) +
    '</div>';
}

// Limits with and without Token Optimizer: per window, the used share and what
// it would be without. Live windows first, then the last stored meter reading;
// with neither, the window grid is left out.
function savingsLimitWindows(rw, ratio, versus) {
  // What the second number is measured against: a time without Token
  // Optimizer, or (when it already ran in the baseline month) that month.
  var vs = versus ? esc(versus) : 'at your baseline';
  var f = savingsStoryFmt(), num = f.num;
  var names = { five_hour: '5-hour limit', seven_day: 'Weekly limit' };
  function ok(w) {
    return w && w.used_pct != null && isFinite(Number(w.used_pct)) && Number(w.used_pct) >= 0 && Number(w.used_pct) <= 100;
  }
  var live = (Array.isArray(rw.windows) ? rw.windows : []).filter(ok), rows = live, stored = false;
  if (!rows.length) { rows = (Array.isArray(rw.last_known_windows) ? rw.last_known_windows : []).filter(ok); stored = rows.length > 0; }
  if (!rows.length) return '';
  // One row per window: name, a bar (solid = used now, striped = without
  // Token Optimizer) and the two numbers as stat blocks. The "without" figure
  // is shown plainly, never as an over-the-limit verdict.
  var html = '<div class="st-limits">' + rows.map(function(w) {
    var used = num(w.used_pct), rawWithout = used * ratio;
    var name = names[w.key] || ((w.label || 'window') + ' limit');
    name = name.charAt(0).toUpperCase() + name.slice(1);
    var without = ratio > 0 ? Math.round(rawWithout) : 0;
    var label = Math.round(used) + '% used now' + (ratio > 0 ? ', about ' + without + '% ' + vs : '');
    var stat = ratio > 0
      ? '<span class="st-limit__stat"><span class="st-limit__num">' + without + '%</span> ' + vs + '</span>'
      : '';
    return '<div class="st-limit"><span class="st-limit__name">' + esc(name) + '</span>' +
      '<span class="st-limit__meter" role="img" aria-label="' + esc(label) + '">' +
      (ratio > 0 ? '<span class="st-limit__ghost" style="width:' + Math.min(100, without) + '%"></span>' : '') +
      '<span class="st-limit__fill" style="width:' + Math.round(used) + '%"></span></span>' +
      '<span class="st-limit__stat"><span class="st-limit__used">' + Math.round(used) + '%</span> used now</span>' + stat + '</div>';
  }).join('') + '</div>';
  var ts = Number(rw.meter_ts);
  if (stored && isFinite(ts) && ts > 0) {
    var when = new Date(ts * 1000).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    html += '<p class="st-sub">Last reading, ' + esc(when) + '.</p>';
  }
  return html;
}

// The weekly limit card: how much further your limit goes with Token Optimizer.
// The headline is the cost ratio minus one ("more work fits"), never the
// share-of-cost-avoided figure, which belongs to the transformation card.
function savingsLimitsHtml(data) {
  var f = savingsStoryFmt(), num = f.num;
  var rw = (data && data.runway) || null;
  var warm = typeof keepwarmNetHtml === 'function' ? keepwarmNetHtml(data) : '';
  var warmCard = warm ? '<div class="card st-card"><h2 class="st-h">Keep-warm and your limits</h2>' + warm + '</div>' : '';
  var sv = (data && data.savings) || {}, ba = sv.before_after || {};
  var action = sv.action_savings || {}, si = sv.since_install || {};
  if (num(si.total_usd) < 0 || num(action.total_usd) + Math.max(0, num(action.routing_usd)) < 0 ||
      ba.transformation_state === 'net_negative' || si.pricing_complete === false || action.pricing_complete === false) return warmCard;
  var weekly = typeof weeklyLimitCardHtml === 'function' ? weeklyLimitCardHtml(data, warm) : '';
  if (weekly) return weekly;
  if (!rw || typeof rw !== 'object') return warmCard;
  if (savingsUnitsDisagree((data || {}).savings)) return warmCard;
  var actual = num(ba.actual_monthly_usd), before = num(ba.counterfactual_monthly_usd);
  var ratio = ba.transformation_state === 'ok' && actual > 0 && before > actual ? before / actual : 0;
  var gainFb = sv.capacity_gain || {};
  if (!(ratio > 1) && gainFb.kind === 'same_budget' && Number(gainFb.pct) > 0) {
    return '<div class="card st-card st-limits-card"><div class="st-limits__head"><h2 class="st-h">Your limits go further</h2>' +
      '<p class="st-limits__mega"><span class="st-mega st-mega--usd st-mega--card">+' + Math.round(Number(gainFb.pct)) + '%</span></p>' +
      '<p class="st-lead">more work from the same budget, counted from what Token Optimizer itemized in the last ' + savingsN(Number(gainFb.window_days) || 30, 'day') + '</p></div>' +
      '<div class="st-limits__body">' + savingsLimitsLifetime(data) + warm +
      '</div></div>';
  }
  if (!(ratio > 1)) return warmCard;
  var pctGain = Math.round((ratio - 1) * 100);
  // Weekly window first; the 5-hour window is the fallback when no weekly
  // reading exists. Live meter readings beat the last stored one.
  function okWin(w) {
    return w && w.used_pct != null && isFinite(Number(w.used_pct)) && Number(w.used_pct) >= 0 && Number(w.used_pct) <= 100;
  }
  var live = (Array.isArray(rw.windows) ? rw.windows : []).filter(okWin);
  var stored = live.length ? [] : (Array.isArray(rw.last_known_windows) ? rw.last_known_windows : []).filter(okWin);
  var pool = live.length ? live : stored;
  var win = pool.filter(function(w) { return w.key === 'seven_day'; })[0] || pool[0] || null;
  var used = win ? num(win.used_pct) : 0;
  var rawWithout = used * ratio;
  var withSuffix = win && win.key === 'five_hour' ? 'used in this 5-hour window' : 'used this week';
  var withoutTxt = rawWithout >= 100
    ? 'about ' + Math.round(rawWithout) + '%: right at your limit'
    : Math.round(rawWithout) + '%';
  // The bar names the user's own baseline: before install when that history exists, else the earliest tracked month.
  var poolUnit = (ba.session_weight_pool || {}).work_unit;
  var unitName = SAVINGS_UNIT[poolUnit] || 'request';
  var preInstall = /before you installed/i.test(String((ba.baseline_provenance || {}).lead || ''));
  var barLabel = preInstall ? 'At your cost per ' + unitName + ' before you installed' : 'At your earliest month\u2019s cost per ' + unitName;
  var bars = win
    ? '<div class="st-limitbar"><div class="st-limitbar__label"><span>' + esc(barLabel) + '</span>' +
        '<span class="st-limitbar__val">' + esc(withoutTxt) + '</span></div>' +
        '<div class="st-limitbar__track"><span class="st-limitbar__fill st-limitbar__fill--ghost" style="width:' + Math.min(100, Math.round(rawWithout)) + '%"></span></div></div>' +
      '<div class="st-limitbar"><div class="st-limitbar__label"><span>Now</span>' +
        '<span class="st-limitbar__val">' + Math.round(used) + '% ' + esc(withSuffix) + '</span></div>' +
        '<div class="st-limitbar__track"><span class="st-limitbar__fill" style="width:' + Math.round(used) + '%"></span></div></div>'
    : '<p class="st-sub">No weekly limit reading right now; the comparison comes from your usage history.</p>';
  // One-line basis: what the "before" side is, with friendly dates.
  var prov = ba.baseline_provenance || {};
  var basisSrc = String(prov.lead || 'compared with your earliest tracked month.');
  var basis = basisSrc.replace(/(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})/g, function(m, a, b) {
    return f.day(a) + ' to ' + f.day(b);
  }).replace(/^compared with /i, 'Compared with ').replace(/\.?$/, '.');
  basis = basis.charAt(0).toUpperCase() + basis.slice(1);
  // Method fold: the direct measurement first, then what the rest is made of.
  var direct = num(rw.extra_work_pct);
  var provider = (data && data.runtime) === 'codex' ? 'OpenAI' : 'Anthropic';
  var methodLines = [];
  if (direct > 0) methodLines.push('Measured directly by Token Optimizer: about ' + (Math.round(direct * 10) / 10) + '% more work per token');
  if (num(rw.estimated_work_pct) > 0) methodLines.push('This includes estimated savings, converted using your usage costs');
  methodLines.push('The gap to the figure above is not attributed: it can include your setup, habits and model choices');
  if (prov.owner_note) methodLines.push(prov.owner_note);
  if (prov.claim) methodLines.push('Token Optimizer was already running in that month, so this is not a comparison with a time before it');
  methodLines.push(provider + "'s own improvements in that time are not separated out");
  var method = '<ul>' + methodLines.map(function(l) { return '<li>' + esc(l) + '</li>'; }).join('') + '</ul>';
  return '<div class="card st-card st-limits-card">' +
    '<div class="st-limits__head">' +
      '<h2 class="st-h">Your limits, then and now</h2>' +
      '<p class="st-limits__mega"><span class="st-mega st-mega--card">' + pctGain + '%</span></p>' +
      '<p class="st-lead">more work fits in your weekly limit, per ' + esc(unitName) + ', range not measured, not attributed to Token Optimizer</p>' + savingsOtherUnits(((data.savings || {}).capacity_gain || {}).other_units) +
    '</div>' +
    '<div class="st-limits__body">' +
      bars + warm +
      '<p class="st-sub">' + esc(basis) + '</p>' + savingsLimitsLifetime(data) +
      (win && !live.length ? '<p class="st-sub">Last reading from your meter history.</p>' : '') +
      f.fold('How this is calculated', method) +
    '</div></div>';
}

// Still on the table: computable opportunities per period, each with one
// action. A part the data cannot size is left out. Never part of any
// savings total.
function savingsOnTableHtml(data, extras) {
  extras = extras || {};
  var fixes = extras.fixes || {};
  var f = savingsStoryFmt(), num = f.num, has = f.has, usd = f.usd, tok = f.tok, count = f.count;
  var s = (data && data.savings) || {};
  var days = Number(s.period_days) || 30;
  var mr = s.model_routing || {};
  var lb = s.skill_listing_budget;
  var rows = [], how = [];
  if (num(mr.potential_cost_usd) > 0) {
    var target = String(mr.target_model || '');
    var name = /sonnet/i.test(target) ? 'Sonnet' : /haiku/i.test(target) ? 'Haiku' : 'a lighter model';
    var frac = has(mr.routable_fraction) ? Math.round(num(mr.routable_fraction) * 100) : null;
    rows.push({ key: 'routing', label: 'Model routing', action: 'Send routine work to ' + name, usd: num(mr.potential_cost_usd), fix: fixes.routing || null });
    how.push('<li>Model routing: if ' + (frac != null ? 'about ' + frac + '% of' : 'part of') + ' your Opus work ran on ' + name + ', new input and output priced at API rates. An assumption about your own work.</li>');
  }
  // The skill-listing row appears only when the user's own history sizes it;
  // with no earlier listing to compare, it is left out (never "Measuring").
  if (lb && typeof lb === 'object' && lb.available && num(lb.cost_usd) > 0) {
    var bm = /^\d{4}-\d{2}$/.test(lb.baseline_month || '') ? new Date(lb.baseline_month + '-01T00:00:00').toLocaleDateString('en-US', { month: 'short', year: 'numeric' }) : '';
    rows.push({ key: 'skills', label: 'Skill listing', action: 'Trim the skill list budget', usd: num(lb.cost_usd), fix: fixes.skills || null });
    how.push('<li>Skill listing: your skill list grew from ' + count(lb.baseline_chars) + ' to ' + count(lb.current_chars) + (lb.current_chars == 1 ? ' character' : ' characters') + ' per message' + (bm ? ' since ' + esc(bm) : '') +
      '. Trimming it back is worth the ' + tok(lb.growth_tokens) + '-token difference &times; ' + savingsN(lb.calls, 'call') + ' on this computer in the last ' + savingsN(lb.period_days || days, 'day') + ' &times; each call&rsquo;s cache-read price.</li>');
  }
  if (!rows.length) return '';
  var total = rows.reduce(function(a, r) { return a + r.usd; }, 0);
  function fixBtn(r) {
    var fx = r.fix;
    if (!fx || !fx.view) return '';
    return '<button type="button" class="st-fix" data-goto-view="' + esc(fx.view) + '"' +
      (fx.idx != null && fx.idx !== '' ? ' data-goto-idx="' + esc(String(fx.idx)) + '"' : '') + '>Go to fix</button>';
  }
  var changeWord = rows.length === 1 ? 'this change' : (rows.length === 2 ? 'these two changes' : 'these ' + rows.length + ' changes');
  return '<div class="card st-table">' +
    '<h2 class="st-h">' + (s.overall_headline ? 'Could save (not saved yet)' : 'Still on the table') + '</h2>' +
    '<div class="st-table__body"><p class="st-mega__item st-mega__item--card">' +
      '<span class="st-mega st-mega--route st-mega--card">' + usd(total) + '</span><span class="st-mega__unit">more every ' + savingsN(days, 'day') + ' if you make ' + changeWord + '</span></p>' +
    '<div class="st-table__rows"><ul class="st-rows st-rows--card">' + rows.map(function(r) {
      return '<li><span>' + esc(r.label) + '<span class="st-sub">' + esc(r.action) + '</span></span>' +
        '<span class="st-fixcell"><span class="st-v">' + usd(r.usd) + '</span>' + fixBtn(r) + '</span></li>';
    }).join('') + '</ul>' +
    f.fold('How each one is sized', '<ul>' + how.join('') + '</ul><p>Valued at API rates, per ' + savingsN(days, 'day') + '. None of this is in any savings total.</p>') +
    (Array.isArray(extras.parts) && extras.parts.length
      ? f.fold('More changes you could make',
        '<p>More changes to your setup or habits, beyond ' + (s.overall_headline ? 'Could save' : 'Still on the table') + '. None of this is in any total above.</p>' +
        extras.parts.map(function(p) { return '<p>' + esc(p) + '</p>'; }).join('') +
        (extras.optimizerHint ? '<p>Run <strong>/token-optimizer</strong> and follow its suggestions to claim it.</p>' : ''))
      : '') +
    '</div></div></div>';
}

// Cost per message: shown only when it fell at least 10% from the first month.
function savingsCostTrendHtml(raw) {
  var trend = (raw || []).filter(function(p) {
    return p && /^\d{4}-\d{2}$/.test(String(p.month)) && isFinite(Number(p.index)) && Number(p.index) >= 0;
  });
  if (trend.length < 2) return '';
  var start = Number(trend[0].index), latest = Number(trend[trend.length - 1].index);
  if (!(start > 0) || latest > start * 0.9) return '';
  var down = Math.round((1 - latest / start) * 100);
  var first = new Date(trend[0].month + '-01T00:00:00'), last = new Date(trend[trend.length - 1].month + '-01T00:00:00');
  var since = first.toLocaleDateString('en-US', first.getFullYear() === last.getFullYear() ? { month: 'long' } : { month: 'long', year: 'numeric' });
  var maxIndex = Math.max.apply(null, trend.map(function(p) { return Number(p.index); })) || 1;
  var points = trend.map(function(p, i) { return (i * 500 / (trend.length - 1)).toFixed(1) + ',' + (90 - Number(p.index) / maxIndex * 80).toFixed(1); }).join(' ');
  var ticks = trend.map(function(p, i) { if (i !== trend.length - 1 && i % Math.ceil(trend.length / 6)) return ''; var d = new Date(p.month + '-01T00:00:00'), x = 20 + i * 460 / (trend.length - 1); return '<text x="' + x.toFixed(1) + '" y="115" text-anchor="middle" fill="currentColor" font-size="11">' + esc(d.toLocaleDateString('en-US', {month:'short'})) + '</text>'; }).join('');
  return '<div class="card wide st-card"><h2 class="st-h">Cost per message down ' + down + '% since ' + esc(since) + '</h2>' +
    '<p class="st-lead">Indexed to the first month, at the same current model-family reference prices as the transformation card. This trend is per message and is not attributed to Token Optimizer.</p>' +
    '<p>Start ' + Math.round(start) + ' &middot; Latest ' + Math.round(latest) + '</p>' +
    '<svg viewBox="0 0 500 120" role="img" aria-label="Monthly cost per message index" style="width:100%;height:140px">' +
    '<polyline fill="none" stroke="currentColor" stroke-width="3" points="' + points + '"></polyline>' + ticks + '</svg></div>';
}

function savingsPerSessionHtml(ps, overhead) {
  var f = savingsStoryFmt(), num = f.num, has = f.has;
  ps = ps || {};
  var bp = ps.by_place || {};
  var rows = [['On this computer', bp.local], ['Cloud sessions', bp.cloud]].filter(function(r) {
    return r[1] && num(r[1].sessions) > 0 && has(r[1].net_median);
  });
  if (!rows.length && num(ps.sessions) > 0 && has(ps.net_median)) rows = [['All sessions', ps]];
  if (!rows.length) return '';
  overhead = overhead || {};
  return '<p><strong>Per session, share of that session&rsquo;s own context that never got sent</strong></p><ul>' + rows.map(function(r) {
      var v = r[1];
      return '<li>' + r[0] + ': typical ' + f.pct(v.net_median) + (has(v.net_p75) ? ', top quarter ' + f.pct(v.net_p75) + ' or more' : '') +
        ' (' + savingsN(v.sessions, 'session') + ')</li>';
    }).join('') + '</ul><p>Medians of sessions with ledger entries, after subtracting the notes Token Optimizer itself adds' +
    (num(overhead.usd) > 0 ? ' (' + savingsTok(overhead.reread_tokens) + ' re-read, about ' + f.usd(overhead.usd) + ')' : '') +
    '. Cloud means the session&rsquo;s events were rebuilt from its transcript because its hooks ran on another machine.</p>' +
    (bp.local && bp.local.best && bp.local.best.filtered ? '<p>Best local session is selected among sessions with at least 20 turns because the unfiltered best was small.</p>' : '');
}

// Since-install total: every component plus the routing estimate. `all` is the
// big number; measured, estimated and routing are its split.
function savingsSinceInstall(data) {
  var f = savingsStoryFmt(), num = f.num, has = f.has;
  var si = ((data && data.savings) || {}).since_install || {};
  var ai = si.all_in || {};
  var c = ai.components_usd || {}, ownCost = savingsCosts(ai.estimates_usd), estimated = num(ai.estimated_usd) + ownCost, early = Math.max(0, num((ai.estimates_usd || {}).autocompact_window_estimated)), earlyCost = savingsEarlyLoss(ai.estimates_usd), rest = Math.round((estimated - early) * 100) / 100;
  if (!(num(si.days) > 0)) return null;
  var parts = [['Context removed', c.logged], ['Cheaper cache writes', c.class_premium], ['Re-reads avoided', c.reread], ['Earlier auto-compact (estimated)', early, earlyCost], ['Estimates', rest]]
    .filter(function(p) { return p[2] || num(p[1]) !== 0; });
  if (!parts.length && !num(ai.routing_usd) && !num(ai.total_usd)) return null;
  var date = si.install_date ? new Date(si.install_date + 'T00:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }) : '';
  var base = num(c.logged) + num(c.class_premium) + num(c.reread) + estimated;
  var routing = ai.routing_pending ? 0 : (has(c.routing_estimated) || has(c.routing_measured))
    ? num(c.routing_estimated) + num(c.routing_measured)
    : (has(ai.routing_usd) ? num(ai.routing_usd) : 0);
  var all = has(ai.total_usd) ? num(ai.total_usd) : base + routing - ownCost;
  return { parts: parts, total: base - ownCost, all: all, cost: Math.max(0, base - estimated) + Math.max(0, estimated) + Math.max(0, routing) - all, routing: routing, estimated: estimated, early: early, earlyCost: earlyCost, rest: rest, measured: base - estimated,
           days: num(si.days), date: date, excluded: si.excluded_usd || null };
}

// "Where your sessions ran" fold body, for the caller's row of folds.
function savingsCoverageFold(data) {
  if (!savingsStoryOn(data)) return '';
  var f = savingsStoryFmt();
  var cov = data.savings.session_effect.coverage || {};
  var classes = cov.classes || {};
  var items = [
    ['ledger', 'Counted in the ledger'], ['logged_no_ledger', 'Logged, no repeat-read record'],
    ['ran_unlogged', 'Ran, not in the ledger yet'], ['not_ran', 'Token Optimizer did not run'],
    ['unknown', 'Not scanned yet (transcript missing)']
  ].filter(function(c) { return classes[c[0]] && f.num(classes[c[0]].sessions) > 0; });
  if (!items.length) return '';
  return f.fold('Where your sessions ran', '<ul>' + items.map(function(c) {
    var k = classes[c[0]];
    return '<li>' + c[1] + ': ' + savingsN(k.sessions, 'session') + ', ' + f.pct(k.traffic_share) + ' of all your traffic</li>';
  }).join('') + '</ul><p>A session counts as covered only on evidence: a ledger row, a logged event, or Token Optimizer&rsquo;s own note in its transcript.</p>');
}

// Health tab: context quality and hook time-outs, moved off the Savings tab.
function healthNotesHtml(data) {
  if (!savingsStoryOn(data)) return '';
  var f = savingsStoryFmt();
  var out = '';
  var qt = (data.trends && data.trends.quality_trend) || [];
  var wsum = 0, wn = 0;
  qt.forEach(function(r) {
    var q = Number(r.avg_quality) || 0, n = Number(r.sessions) || 0;
    if (q > 0 && n > 0) { wsum += q * n; wn += n; }
  });
  if (wn > 0) {
    var avg = Math.round(wsum / wn);
    var vals = qt.map(function(r) { return Number(r.avg_quality) || 0; }).filter(function(v) { return v > 0; });
    var trend = '';
    if (vals.length >= 6) {
      var h = Math.floor(vals.length / 2);
      var d = vals.slice(-h).reduce(function(a, b) { return a + b; }, 0) / h - vals.slice(0, h).reduce(function(a, b) { return a + b; }, 0) / h;
      trend = d > 3 ? 'up over the period' : (d < -3 ? 'down over the period' : 'steady over the period');
    }
    out += '<div class="card wide st-health">' +
      '<h2 class="st-h">Context quality</h2>' +
      '<p class="st-big">Your context scored <span class="st-num">' + avg + '</span> out of 100 on average' + (trend ? ', ' + trend : '') + '.</p>' +
      '<div class="st-ratio__track st-quality" role="img" aria-label="' + avg + ' out of 100"><span class="st-ratio__carry" style="width:' + Math.min(100, Math.max(0, avg)) + '%"></span></div>' +
      f.fold('What this means', '<p>Averaged across your last ' + f.count(wn) + (wn == 1 ? ' session' : ' sessions') + '. The score drops as context fills with stale reads, repeated output and old tool results; tighter context gives sharper answers and fewer compactions.</p>' +
        '<p>The session table above scores single sessions.</p>') +
      '</div>';
  }
  var hs = (data.savings || {}).hook_skips || {};
  if (f.num(hs.overruns) > 0) {
    out += '<div class="card wide st-health">' +
      '<h2 class="st-h">Hook time limits</h2>' +
      '<p class="st-lead">Hooks ran out of time ' + f.count(hs.overruns) + (hs.overruns == 1 ? ' time' : ' times') + (hs.where ? ' ' + esc(hs.where) : '') +
        (f.num(hs.skipped_compressions) > 0 ? ' and skipped about ' + f.count(hs.skipped_compressions) + (hs.skipped_compressions == 1 ? ' compression' : ' compressions') + ' (' + f.pct(hs.skip_rate) + ' of compressible output)' : '') +
        '.</p>' +
      '</div>';
  }
  return out;
}

// "Full ledger and history" fold body in story mode: the hero's own rows to
// the cent, then the since-install sums from the same components. Model
// routing is never added to either total.
function savingsLedgerHtml(data) {
  if (!savingsStoryOn(data)) return '';
  var f = savingsStoryFmt(), num = f.num;
  var s = data.savings || {};
  var B = savingsStoryBands(data);
  var days = Number(s.period_days) || 30;
  var mr = s.model_routing || {};
  var routing30 = f.has(mr.realized_cost_usd) ? num(mr.realized_cost_usd) : num((s.action_savings || {}).routing_usd);
  if (!(routing30 > 0)) routing30 = 0;
  var bandCents = savingsBandCents(B, routing30);
  function row(label, v, tokens) {
    return '<li><span>' + esc(label) + (num(tokens) > 0 ? '<span class="st-sub">' + savingsTok(tokens) + '</span>' : '') +
      '</span><span class="st-v">' + savingsCents(v) + '</span></li>';
  }
  var out = '<h3 class="ts-section-label">Last ' + savingsN(days, 'day') + ', to the cent</h3><ul class="st-rows">' +
    B.measured.map(function(r) { return row(r.label + (r.modeled ? ' (modeled)' : ' (measured)'), r.cents / 100, r.tok); }).join('') +
    B.estimated.map(function(r) { return row(r.label + ' (estimated)', r.cents / 100, r.tok); }).join('') +
    (routing30 > 0 ? row('Model routing (estimated)', bandCents.routing / 100, 0) : '') +
    (bandCents.cost ? '' : '<li><span><strong>Total</strong></span><span class="st-v"><strong>' + savingsCents(bandCents.total / 100) + '</strong></span></li>') + '</ul>' + savingsStays(bandCents.total / 100 + bandCents.cost, bandCents.cost, bandCents.total / 100, B.netted, B.earlyCost);
  var SI = savingsSinceInstall(data);
  if (SI) {
    out += '<h3 class="ts-section-label st-gap">Since you installed' + (SI.date ? ' on ' + esc(SI.date) : '') + ' (' + savingsN(SI.days, 'day') + ')</h3><ul class="st-rows">' +
      SI.parts.map(function(p) { return row(p[0], p[1], 0); }).join('') +
      (SI.routing ? row(savingsRoutingBasis(data).ledger, SI.routing, 0) : '') +
      (SI.cost >= 0.005 || (s.overall_headline && Math.abs(s.overall_headline.usd - SI.all) >= 0.005) ? '' :
        '<li><span><strong>Total</strong></span><span class="st-v"><strong>' + savingsCents(SI.all) + '</strong></span></li>') + '</ul>' + savingsEarlierCounts(s, SI);
  }
  var cp = s.counted_period || {};
  if (cp.pricing_note) out += '<p>' + esc(cp.pricing_note) + '</p>';
  return out;
}
// Setup cleanup rows: every valued trim grouped by day and evidence, plus the
// observed listing/connector reductions, so the rows sum exactly to the
// measured and estimated "Setup cleanup" lines of the 30-day breakdown.
function setupCleanupGroups(sd) {
  var f = savingsStoryFmt(), num = f.num, groups = {}, order = [];
  (sd.trims || []).forEach(function(t) {
    if (!t || t.tier === 'unattributed' || !(num(t.cost_saved_usd) > 0)) return;
    var kind = t.step_measured ? 'step' : t.source === 'dated_archive' ? 'archive' : (t.source === 'attested' || t.tier === 'estimated') ? 'figure' : 'audit';
    var key = (f.day(t.ts) || 'undated') + '|' + kind;
    if (!groups[key]) { groups[key] = {day: f.day(t.ts) || 'undated', kind: kind, tier: t.tier, items: [], usd: 0}; order.push(key); }
    groups[key].items.push(t); groups[key].usd += num(t.cost_saved_usd);
  });
  var words = {step: 'measured by the first-call step', archive: 'estimated from archive', figure: 'your figure', audit: 'recorded by the audit'};
  var out = order.map(function(k) {
    var g = groups[k], one = g.items.length === 1, comps = g.items.map(function(t) { return t.component; });
    var same = comps.every(function(c) { return c === comps[0]; });
    return {label: one ? (g.items[0].label || g.items[0].item || g.items[0].component || 'Setup cleanup')
                       : g.items.length + ' ' + (same && comps[0] ? comps[0] : 'items'),
            sub: g.day + ', ' + words[g.kind], usd: g.usd, tier: g.tier};
  });
  [['budget_observed', 'Skill listing reduction', 'observed on later calls'], ['connector_observed', 'Disconnected connectors', 'observed on later calls']].forEach(function(b) {
    var o = sd[b[0]] || {};
    if (num(o.usd) > 0) out.push({label: b[1], sub: b[2], usd: num(o.usd), tier: 'measured'});
  });
  return out.sort(function(a, b) { return b.usd - a.usd; });
}
