/* ========== PER-LEVER SAVINGS (assets/lever_savings.js) ==========
 * Renders the four per-user savings levers as separate lines with explicit
 * [measured] / [estimated] badges, or "not measured yet" when no action has
 * been observed in this user's sessions. Never fabricates zero or a guess.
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
    return (n < 0 ? '-$' : '$') + Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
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
  var rows = order.map(function(spec) {
    var item = raw[spec.key] || {};
    var label = item.label || spec.label;
    var ok = item.status === 'ok' && item.cost_saved_usd != null && isFinite(Number(item.cost_saved_usd));
    if (!ok) {
      return '<li data-lever="' + esc(spec.key) + '"><span>' + esc(label) +
        '</span><span class="st-v st-sub">not measured yet</span></li>';
    }
    var tier = item.tier === 'measured' ? 'measured' : 'estimated';
    var tokText = fmtTok(item.tokens_saved);
    var ev = Math.round(Number(item.events) || 0);
    var subParts = [];
    if (tokText) subParts.push(tokText);
    if (ev > 0) subParts.push(ev.toLocaleString('en-US') + (ev === 1 ? ' event' : ' events'));
    var sub = subParts.length ? '<span class="st-sub">' + esc(subParts.join(' · ')) + '</span>' : '';
    return '<li data-lever="' + esc(spec.key) + '"><span>' + esc(label) + sub +
      '</span><span class="st-v">' + esc(fmtUsd(item.cost_saved_usd)) +
      ' <span class="st-sub">[' + esc(tier) + ']</span></span></li>';
  }).join('');
  return '<div class="card st-card st-levers" data-card="lever-savings">' +
    '<h2 class="st-h">Savings by lever</h2>' +
    '<ul class="st-rows">' + rows + '</ul>' +
    '<p class="st-sub">Counted only after each action runs in your sessions, priced at each session&rsquo;s model and cache state. Unused-setup trims count only after you apply them.</p>' +
    '</div>';
}
