function keepwarmAutoHealth(data) {
  return (((data || {}).cache_health || {}).keepwarm_auto || {});
}

function keepwarmFmtAbs(v) {
  var a = Math.abs(Number(v) || 0);
  return a > 0 && a < 0.005 ? a.toFixed(4) : a.toFixed(2);
}

function keepwarmNetHtml(data) {
  var auto = keepwarmAutoHealth(data);
  if (!Number(auto.pings_7d) || auto.net_usd_7d == null) return '';
  var net = Number(auto.net_usd_7d), sign = net < 0 ? '&minus;' : '';
  var head = net < 0 ? 'Keep-warm net loss over 7 days: ' : 'Keep-warm net over 7 days: ';
  return '<p>' + head + sign + '$' + keepwarmFmtAbs(net) +
    ' estimated at API rates (' + Number(auto.pings_7d) + (auto.pings_7d == 1 ? ' ping, ' : ' pings, ') +
    Number(auto.proof_failed_7d || 0) + (auto.proof_failed_7d == 1 ? ' failed proof)' : ' failed proofs)') + '.</p>';
}

function keepwarmStateHtml(data) {
  var auto = keepwarmAutoHealth(data);
  var lines = auto.state === 'on' ? '<p>Automatic keep-warm is on, inside open sessions only.</p>' : '';
  if (auto.headless_state === 'on') lines += '<p>Headless keep-warm is on for open terminal and desktop sessions.</p>';
  if (auto.daily_limit_usd > 0 && auto.spent_24h_usd != null && lines) {
    lines += '<p>Daily limit: $' + Number(auto.daily_limit_usd).toFixed(2) + ', pings in 24 hours at API prices: $' +
      Number(auto.spent_24h_usd).toFixed(2) + '. Turn it off with keepwarm-decide set off.</p>';
  }
  if (auto.headless_reason === 'notice-needed' && auto.state !== 'on') {
    lines += '<p>Automatic keep-warm starts after its notice has been shown at a session start. Nothing pings before that.</p>';
  }
  if (auto.headless_reason === 'budget-off') {
    lines += '<p>Automatic keep-warm is off: its daily limit is $0.</p>';
  }
  if (auto.headless_reason === 'settings-unknown') {
    lines += '<p>Automatic keep-warm is off: a saved setting or environment switch could not be understood.</p>';
  }
  if (auto.headless_reason === 'headless-proof') {
    lines += '<p>Headless keep-warm stopped for this installation: a warm-up failed the cache proof.</p>';
  }
  if (auto.reason === 'tripwire' || auto.headless_reason === 'tripwire') {
    lines += '<p>The seven-day safety tripwire stopped automatic warm-ups.</p>';
  }
  return lines;
}

// Keep-warm activity belongs in Health, separate from savings headline claims.
function keepwarmHealthHtml(data) {
  var kw = ((data || {}).cache_health || {}).keepwarm;
  if (!kw) return '';
  if (kw.state === 'platform-gap') return '<div class="card wide"><div class="card-header"><span>Keep-warm</span></div><p>Keep-warm is unavailable on ' + (kw.platform === 'Windows' ? 'Windows' : 'this platform') + '.</p></div>';
  if (kw.state === 'status-unavailable') return '<div class="card wide"><div class="card-header"><span>Keep-warm</span></div><p>Keep-warm status is unavailable.</p></div>';
  var q = kw.quota_value || {}, samples = q.measured || {};
  function meter(sample, label) {
    if (!sample || sample.median_pct == null) return '';
    return '<p>' + label + ': median ' + Number(sample.median_pct).toFixed(3) +
      ' percentage points per ping (' + Number(sample.n || 0) + ' samples).</p>';
  }
  var paused = {
    'negative-net': '30-day net value is negative.',
    'accounting-unavailable': 'cost accounting is unavailable.',
    'kill-switch': 'the environment switch is off.',
    'settings-disabled': 'keep-warm is off in settings.',
    'consent-declined': 'keep-warm is disabled in settings.',
    'tripwire-off': 'the safety tripwire stopped it.'
  };
  var auto = keepwarmStateHtml(data);
  var net30 = Number(kw.net_usd || 0);
  var net30Amt = (net30 < 0 ? '-' : '') + '$' + keepwarmFmtAbs(net30);
  var net30Breakdown = (kw.realized_usd != null && kw.spend_usd != null &&
      (Number(kw.pings_30d) > 0 || Number(kw.realized_usd) > 0 || Number(kw.spend_usd) > 0))
    ? ' (avoided $' + keepwarmFmtAbs(kw.realized_usd) + ' minus pings $' + keepwarmFmtAbs(kw.spend_usd) + ')'
    : '';
  var net30Line = '<p>' + (net30 < 0 ? 'Estimated net loss: ' : 'Estimated net value: ') +
    net30Amt + ' at API rates' + net30Breakdown + '.</p>';
  return '<div class="card wide"><div class="card-header"><span>Keep-warm</span></div>' +
    (auto || '<p>Keep-warm: no automatic pings yet. State: keepwarm-decide status</p>' +
      (paused[kw.gate_reason] ? '<p>Also paused because ' + paused[kw.gate_reason] + '</p>' : '')) +
    (keepwarmNetHtml(data) || '<p>' + Number(kw.pings_7d || 0) + (Number(kw.pings_7d || 0) == 1 ? ' ping' : ' pings') + ' in the last 7 days.</p>') +
    '<p>' + Number(kw.pings_30d || 0) + (Number(kw.pings_30d || 0) == 1 ? ' ping' : ' pings') + ' in the last 30 days.</p>' +
    (Number(kw.manual_pings_30d || 0) ? '<p>' + Number(kw.manual_pings_30d) + (kw.manual_pings_30d == 1 ? ' manual warm-up' : ' manual warm-ups') + ' from the Claude Code mod.</p>' : '') +
    net30Line +
    meter(samples.five_hour, '5-hour limit') + meter(samples.seven_day, 'Weekly limit') +
    ((!samples.five_hour || samples.five_hour.median_pct == null) &&
      (!samples.seven_day || samples.seven_day.median_pct == null) ?
      '<p>Limit impact has not been measured yet.</p>' : '') + '</div>';
}
