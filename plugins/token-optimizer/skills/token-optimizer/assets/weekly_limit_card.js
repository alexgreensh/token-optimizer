/* ========== WEEKLY LIMIT CARD (assets/weekly_limit_card.js) ==========
 * How much longer a weekly limit lasts with Token Optimizer, from everything it
 * saved since install (measured, estimated and model routing, the same total as
 * the hero) against what that period cost on the reference card.
 * Extra work that fits = saved / spend. A week that ran out at hour 168
 * without Token Optimizer runs 168 x that share longer with it.
 * Returns '' when either figure is missing, so the older card shows instead.
 */
// True when the weekly limit card renders. The short-window capacity line
// (e.g. "+5%, last 7 days") is then hidden, so the page shows one capacity figure.
function weeklyLimitShown(data) {
  return !!weeklyLimitCardHtml(data, '');
}
function weeklyLimitCardHtml(data, warm) {
  var f = savingsStoryFmt(), num = f.num;
  var sv = (data || {}).savings || {}, si = sv.since_install || {};
  // The hero's stored since-install balance when there is one, so both cards agree.
  var head = sv.overall_headline || {};
  var action = sv.action_savings || {};
  if (num(si.total_usd) < 0 || si.pricing_complete === false || action.pricing_complete === false ||
      num(action.total_usd) + Math.max(0, num(action.routing_usd)) < 0 || (sv.before_after || {}).transformation_state === 'net_negative') return '';
  var saved = f.has(head.usd) ? num(head.usd) : num(si.total_usd), spend = num(si.spend_usd);
  if (!(saved > 0 && spend > 0)) return '';
  var more = saved / spend;
  var hours = 168 * more;
  // Under one hour a week reads as nothing gained; the older card shows instead.
  if (hours < 1) return '';
  var plural = function(n, one) { return n + (n === 1 ? ' ' + one : ' ' + one + 's'); };
  var wholeHours = Math.round(hours);
  var big = hours >= 36 ? plural(Math.round(hours / 24 * 10) / 10, 'day') : plural(wholeHours, 'hour');
  var pct = Math.round(more * 1000) / 10;
  var rw = (data && data.runway) || {};
  function ok(w) {
    return w && w.key === 'seven_day' && w.used_pct != null && isFinite(Number(w.used_pct)) && Number(w.used_pct) >= 0 && Number(w.used_pct) <= 100;
  }
  var live = (Array.isArray(rw.windows) ? rw.windows : []).filter(ok);
  var win = live[0] || (Array.isArray(rw.last_known_windows) ? rw.last_known_windows : []).filter(ok)[0] || null;
  var bars = '';
  if (win) {
    var used = num(win.used_pct), without = used * (1 + more);
    var bar = function(label, val, width, ghost) {
      return '<div class="st-limitbar"><div class="st-limitbar__label"><span>' + label + '</span>' +
        '<span class="st-limitbar__val">' + val + '</span></div>' +
        '<div class="st-limitbar__track"><span class="st-limitbar__fill' + (ghost ? ' st-limitbar__fill--ghost' : '') +
        '" style="width:' + Math.min(100, Math.round(width)) + '%"></span></div></div>';
    };
    bars = bar('Your week now', Math.round(used) + '% used', used, false) +
      bar('The same week without Token Optimizer', (without >= 100 ? 'over your limit' : 'about ' + Math.round(without) + '% used'), without, true) +
      (live.length ? '' : '<p class="st-sub">From your last weekly limit reading.</p>');
  }
  var since = si.install_date ? f.day(si.install_date) : 'install';
  var method = '<ul>' +
    '<li>Saved since ' + esc(since) + ': ' + savingsCents(saved) + ', the same total as the top of this page (measured, estimated and model routing).</li>' +
    '<li>What the same period cost, at today’s ' + esc(String(si.spend_basis || 'reference card')) + ' prices: ' + savingsCents(spend) + '.</li>' +
    '<li>Extra work that fits in the same limit: ' + savingsCents(saved) + ' ÷ ' + savingsCents(spend) + ' = ' + pct + '%. Over a 7-day week that is ' + plural(wholeHours, 'more hour') + ' of work.</li>' +
    '<li>Weekly limits are metered by the provider in its own units. Dollars at one fixed price card stand in for that meter, so this is an estimate.</li>' +
    '</ul>';
  return '<div class="card st-card st-limits-card st-limits-card--stack">' +
    '<div class="st-limits__head">' +
      '<h2 class="st-h">Your weekly limit lasts longer in the API-price model</h2>' +
      '<p class="st-limits__mega"><span class="st-mega st-mega--usd st-mega--card">+' + esc(big) + '</span></p>' +
      '<p class="st-lead">of equivalent work per week, about +' + pct + '% more work at the same API budget since ' + esc(since) + ' (estimated). Actual subscription limits are metered separately.</p>' +
    '</div>' +
    '<div class="st-limits__body">' + bars + (warm || '') + f.fold('How this is calculated', method) + '</div></div>';
}
