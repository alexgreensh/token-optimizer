/* ========== PER-LEVER SAVINGS (assets/lever_savings.js) ==========
 * Renders per-user savings levers as separate lines with explicit
 * [measured] / [observed] / [estimated] badges, or "not measured yet" when no
 * action has been observed in this user's sessions. Keeps observed and
 * estimated tiers strictly separate and never fabricates zero or a guess.
 * Inlined into dashboard.html by scripts/dashboard_assets.py.
 */
function leverSavingsHtml(data) {
  var s = (data && data.savings) || {};
  var raw = s.lever_savings;
  if (!raw || typeof raw !== 'object') return '';
  var order = [
    { key: 'carry_result_shrink', label: 'Lossless tool-result shrink', defTier: 'measured' },
    { key: 'unused_setup', label: 'Unused-setup trims', defTier: 'estimated' },
    { key: 'cache_write_policy', label: 'Cache-write policy & breaks', defTier: 'estimated' },
    { key: 'keepwarm', label: 'Keep-warm across breaks', defTier: 'estimated' }
  ];
  function fmtUsd(v) {
    var n = Number(v);
    if (!isFinite(n)) return 'not measured yet';
    var a = Math.abs(n), digits = (a > 0 && a < 0.005) ? 4 : 2;
    return (n < 0 ? '-$' : '$') + a.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }
  function fmtTok(v) {
    var n = Number(v);
    if (!isFinite(n) || n === 0) return '';
    var a = Math.abs(n), sign = n < 0 ? '-' : '';
    if (a >= 1e9) return sign + (a / 1e9).toFixed(2) + 'B tokens';
    if (a >= 1e6) return sign + (a / 1e6).toFixed(1) + 'M tokens';
    if (a >= 1e3) return sign + Math.round(a / 1e3) + 'K tokens';
    return sign + Math.round(a).toLocaleString('en-US') + (Math.round(a) === 1 ? ' token' : ' tokens');
  }
  function normTier(t, fallback) {
    if (t === 'measured' || t === 'observed' || t === 'estimated') return t;
    return fallback || 'estimated';
  }
  function renderRow(key, label, item, defTier) {
    var ok = item && (item.status === 'ok' || (item.status == null && Number(item.events) > 0)) &&
      item.cost_saved_usd != null && isFinite(Number(item.cost_saved_usd));
    if (!ok) {
      return '<li data-lever="' + esc(key) + '"><span>' + esc(label) +
        '</span><span class="st-v st-sub">not measured yet</span></li>';
    }
    var tier = normTier(item.tier, defTier);
    var usdVal = Number(item.cost_saved_usd);
    var isLoss = usdVal < 0;
    var tokText = fmtTok(item.tokens_saved);
    var ev = Math.round(Number(item.events) || 0);
    var subParts = [];
    if (tokText) subParts.push(tokText);
    if (item.avoided_rewrite_usd != null && item.ping_cost_usd != null &&
        isFinite(Number(item.avoided_rewrite_usd)) && isFinite(Number(item.ping_cost_usd))) {
      subParts.push('avoided ' + fmtUsd(item.avoided_rewrite_usd) + ' - pings ' + fmtUsd(item.ping_cost_usd));
    }
    if (item.cohort_ttl_events > 0 && item.cohort_ttl_usd != null && isFinite(Number(item.cohort_ttl_usd))) {
      var cohUsd = Number(item.cohort_ttl_usd);
      subParts.push('cohort TTL ' + fmtUsd(cohUsd) + (cohUsd < 0 ? ' net loss' : '') + ' [estimated]');
    }
    if (ev > 0) subParts.push(ev.toLocaleString('en-US') + (ev === 1 ? ' event' : ' events'));
    var sub = subParts.length ? '<span class="st-sub">' + esc(subParts.join(' · ')) + '</span>' : '';
    var lossAttr = isLoss ? ' data-loss="true"' : '';
    var valText = fmtUsd(usdVal) + (isLoss ? ' net loss' : '');
    return '<li data-lever="' + esc(key) + '"' + lossAttr + ' data-tier="' + esc(tier) + '"><span>' + esc(label) + sub +
      '</span><span class="st-v">' + esc(valText) +
      ' <span class="st-sub">[' + esc(tier) + ']</span></span></li>';
  }
  var rows = order.map(function(spec) {
    var item = raw[spec.key] || {};
    return renderRow(spec.key, item.label || spec.label, item, spec.defTier);
  });
  var attObs = raw.attachment_waste_observed || s.attachment_waste_observed;
  var attEst = raw.attachment_waste_estimated || s.attachment_waste_estimated;
  if (attObs && typeof attObs === 'object') {
    rows.push(renderRow('attachment_waste_observed', attObs.label || 'Attachment repeats deduped', attObs, 'observed'));
  }
  if (attEst && typeof attEst === 'object') {
    rows.push(renderRow('attachment_waste_estimated', attEst.label || 'Attachment hygiene avoided', attEst, 'estimated'));
  }
  return '<div class="card st-card st-levers" data-card="lever-savings">' +
    '<h2 class="st-h">Savings by lever</h2>' +
    '<ul class="st-rows">' + rows.join('') + '</ul>' +
    '<p class="st-sub">Counted only after each action runs in your sessions, priced at each session&rsquo;s model and cache state. Observed and estimated tiers are kept separate.</p>' +
    '</div>';
}
