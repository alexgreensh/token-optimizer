/* ========== PER-LEVER SAVINGS (assets/lever_savings.js) ==========
 * Renders the per-user savings levers as separate lines with explicit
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
    { key: 'tool_loading', label: 'Tools loaded on demand', defTier: 'measured' },
    { key: 'listing_trim', label: 'Shorter MCP and agent guides', defTier: 'measured' },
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
  var rows = order.map(function(spec) {
    var item = raw[spec.key] || {};
    var label = item.label || spec.label;
    var ok = item.status === 'ok' && item.cost_saved_usd != null && isFinite(Number(item.cost_saved_usd));
    if (!ok) {
      return '<li data-lever="' + esc(spec.key) + '"><span>' + esc(label) +
        '</span><span class="st-v st-sub">not measured yet</span></li>';
    }
    var tier = item.tier === 'measured' ? 'measured' : 'estimated';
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
    if (ev > 0) subParts.push(ev.toLocaleString('en-US') + (ev === 1 ? ' event' : ' events'));
    if (Array.isArray(item.tools) && item.tools.length) subParts.push('waiting behind ToolSearch: ' + item.tools.join(', '));
    if (Array.isArray(item.guides) && item.guides.length === 2) {
      subParts.push('last session: ' + item.guides[0] + (item.guides[0] === 1 ? ' MCP server, ' : ' MCP servers, ') +
        item.guides[1] + (item.guides[1] === 1 ? ' agent type' : ' agent types'));
    }
    var sub = subParts.length ? '<span class="st-sub">' + esc(subParts.join(' · ')) + '</span>' : '';
    var lossAttr = isLoss ? ' data-loss="true"' : '';
    var valText = fmtUsd(usdVal) + (isLoss ? ' net loss' : '');
    return '<li data-lever="' + esc(spec.key) + '"' + lossAttr + '><span>' + esc(label) + sub +
      '</span><span class="st-v">' + esc(valText) +
      ' <span class="st-sub">[' + esc(tier) + ']</span></span></li>';
  }).join('');
  return '<div class="card st-card st-levers" data-card="lever-savings">' +
    '<h2 class="st-h">Savings by lever</h2>' +
    '<ul class="st-rows">' + rows + '</ul>' +
    '<p class="st-sub">Counted only after each action runs in your sessions, priced at each session&rsquo;s model and cache state. Unused-setup trims count only after you apply them. Tools you hardly use stay listed by name and load when needed; TOKEN_OPTIMIZER_TOOL_LOADING=0 keeps them all in front. MCP servers and agent types you hardly use are announced by their first sentence and explained in full on first use; TOKEN_OPTIMIZER_LISTING_TRIM=0 announces them all in full.</p>' +
    '</div>';
}
