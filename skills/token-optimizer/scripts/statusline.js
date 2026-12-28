#!/usr/bin/env node
// Token Optimizer - Claude Code Status Line (two-row layout)
//
// Row 1: model | effort | project | context bar used% | Quality grade(score)
// Row 2: savings headline | warnings | duration | Agents | prompt cache | limits
//
// Install: python3 measure.py setup-quality-bar
// The quality score is updated by a UserPromptSubmit hook every ~2 minutes.
// Reads from the most recent per-session quality-cache-*.json for accuracy.
// Effort level comes from the stdin payload (data.effort.level) when Claude
// Code provides it, falling back to settings.json effortLevel on older versions.
// The savings segment is read from the status-bar JSON cache that
// `measure.py status-bar` writes under SNAPSHOT_DIR/status-bar/; this script
// never spawns Python (it runs on every render).

const fs = require('fs');
const path = require('path');
const os = require('os');
const crypto = require('crypto');
const { execFileSync } = require('child_process');

// --- Self-disabling guard ---
// Claude Code has NO plugin uninstall/teardown hook, so a `/plugin uninstall`
// (or a manual `rm -rf` of the plugin tree) can leave this statusLine command
// pointing at a script whose plugin tree has been removed. A missing command
// makes the status line go silently blank with no error surfaced to the user
// (visible only under `claude --debug`). Rather than emit a broken-command
// state, we self-disable: if our own plugin tree is gone (this script's
// directory no longer holds the sibling files a real install always ships),
// exit 0 with no output. A blank status line is exactly what a missing command
// already produces, so this changes nothing while installed and removes the
// dangling-reference state after removal. The guard runs BEFORE reading stdin
// so a deleted tree never pays the parse cost.
//
// We do NOT change the command string shape for existing installs (per the
// locked design decision): the command stays `node '<path>/statusline.js'`.
// When the script file itself is deleted, node fails to load it before this
// guard runs, and the host already renders that as a blank line, so the guard
// targets the partial-removal case (script present, tree gutted).
function _pluginTreeGone() {
  // __dirname is this script's directory: <tree>/skills/token-optimizer/scripts
  // (plugin cache) or <repo>/skills/token-optimizer/scripts (dev/script install).
  // measure.py is the canonical sibling every real install ships alongside
  // statusline.js. If it is gone while statusline.js remains, the plugin tree
  // is being or has been removed, and a working status line would be a lie.
  try {
    if (!fs.existsSync(path.join(__dirname, 'measure.py'))) return true;
  } catch (e) { return true; }
  return false;
}

// --- Clone-path uninstall guard ---
// For plugin-cache installs the statusLine command now points at the marketplace
// CLONE (<claude>/plugins/marketplaces/<mkt>/skills/token-optimizer/scripts/
// statusline.js) so it survives version bumps. But a native `/plugin uninstall
// token-optimizer` removes only the plugin's CACHE tree
// (<claude>/plugins/cache/<mkt>/token-optimizer/<ver>) and leaves the shared
// marketplace clone in place. The clone still ships measure.py next to
// statusline.js, so _pluginTreeGone() stays false and we would render a working
// "ghost" status line for an uninstalled plugin. Detect that: when we are
// running FROM a marketplace clone and no token-optimizer cache install remains
// under the same <plugins> root, the plugin has been uninstalled -> self-disable.
function _pluginUninstalledFromClone() {
  try {
    const parts = __dirname.split(path.sep);
    const mi = parts.lastIndexOf('marketplaces');
    if (mi <= 0) return false;               // not running from a clone
    const marketplace = parts[mi + 1];
    if (!marketplace) return false;
    const pluginsDir = parts.slice(0, mi).join(path.sep);  // <claude>/plugins
    const cachePluginDir = path.join(pluginsDir, 'cache', marketplace, 'token-optimizer');
    // A live plugin-cache install has at least one <version> dir here. The dir
    // gone (or emptied) means `/plugin uninstall` removed the cache tree.
    if (!fs.existsSync(cachePluginDir)) return true;
    return fs.readdirSync(cachePluginDir).length === 0;
  } catch (e) {
    // Never blank a healthy line on an unexpected error: a lingering ghost is
    // strictly less harmful than blanking a working status line.
    return false;
  }
}

if (_pluginTreeGone() || _pluginUninstalledFromClone()) {
  process.exit(0);
}

// Claude Code's config dir. Mirrors runtime_env.claude_home(): honor
// CLAUDE_CONFIG_DIR when it is an ABSOLUTE, EXISTING, NON-SYMLINK directory,
// else ~/.claude. Hard-coding ~/.claude here split state with the Python hooks
// for relocated configs (#198): live-fill/rate-limits landed in ~/.claude while
// the hooks read $CLAUDE_CONFIG_DIR, and the quality cache was read from the
// wrong side. Any divergence from the Python rules reintroduces that split.
function _claudeHome() {
  const fallback = path.join(os.homedir(), '.claude');
  const raw = (process.env.CLAUDE_CONFIG_DIR || '').trim();
  if (!raw) return fallback;
  try {
    const win = process.platform === 'win32';
    // Path.expanduser() parity: only a bare ~ or ~/ (also ~\ on Windows).
    const tilde = win ? /^~(?=$|[\\/])/ : /^~(?=$|\/)/;
    let p = tilde.test(raw) ? os.homedir() + raw.slice(1) : raw;
    // pathlib parity: drop empty and '.' segments, keep '..'. A trailing slash
    // would make lstat follow a symlink pathlib rejects, and collapsing '..'
    // lexically lands somewhere else under a symlinked parent.
    const root = path.parse(p).root;
    const segs = p.slice(root.length).split(win ? /[\\/]+/ : /\/+/);
    p = root + segs.filter(s => s && s !== '.').join(path.sep);
    // pathlib on Windows needs a drive or UNC root: a bare \foo is relative
    // there, while Node's isAbsolute() would accept it.
    const absolute = win ? /^([a-zA-Z]:[\\/]|[\\/]{2})/.test(p) : path.isAbsolute(p);
    if (absolute) {
      const st = fs.lstatSync(p);  // lstat: a symlink is never isDirectory()
      // realpath, like Python's resolve(), so '..' after a symlinked parent
      // names the same physical dir on both sides. .native on purpose: the JS
      // realpathSync collapses '..' lexically before resolving.
      const real = () => { try { return fs.realpathSync.native(p); } catch (e) { return path.resolve(p); } };
      if (st.isDirectory()) return real();
      // Python's is_symlink() is False for a Windows junction (the usual way to
      // relocate a dir without admin rights), so it accepts one. Node's lstat
      // reports junctions as symlinks and cannot tell them apart, so accept any
      // reparse point that resolves to a directory on Windows. The one residual
      // mismatch is a true directory symlink there, which needs admin rights or
      // Developer Mode and is far rarer than a junction.
      if (win && st.isSymbolicLink() && fs.statSync(p).isDirectory()) return real();
    }
  } catch (e) {}
  return fallback;
}
const CLAUDE_HOME = _claudeHome();

// ---- OSC 8 hyperlink support ----
// Emit \x1b]8;;URL\x07TEXT\x1b]8;;\x07 only where the terminal is known to
// render it; everywhere else the segment stays plain text (the approved
// artboard's fallback). TOKEN_OPTIMIZER_HYPERLINKS=0/1 forces either way.
// tmux/screen are treated as unsupported: passthrough needs allow-passthrough
// AND a capable outer terminal, neither of which is detectable here.
function _supportsOsc8() {
  try {
    const env = process.env;
    const override = String(env.TOKEN_OPTIMIZER_HYPERLINKS || '').trim().toLowerCase();
    if (override === '0' || override === 'false' || override === 'off') return false;
    if (override === '1' || override === 'true' || override === 'on') return true;
    if (env.TMUX || env.STY) return false;
    const tp = String(env.TERM_PROGRAM || '').toLowerCase();
    if (['iterm.app', 'wezterm', 'kitty', 'ghostty', 'vscode', 'visual studio code',
         'hyper', 'tabby', 'warpterminal', 'alacritty', 'rio', 'contour',
         'mintty', 'cursor', 'windsurf'].includes(tp)) return true;
    if (tp === 'apple_terminal') return false;
    if (env.WT_SESSION || env.KONSOLE_VERSION || env.ALACRITTY_WINDOW_ID ||
        env.ALACRITTY_LOG || env.KITTY_WINDOW_ID || env.GHOSTTY_RESOURCES_DIR) return true;
    if (/foot|wezterm|kitty|alacritty|ghostty|contour|rio/.test(String(env.TERM || '').toLowerCase())) return true;
    const vte = parseInt(env.VTE_VERSION || '0', 10);
    if (vte >= 5000) return true;
    return false;
  } catch (e) {
    return false;
  }
}

// ---- Status-bar cache (savings headline) ----
// measure.py resolves SNAPSHOT_DIR as TOKEN_OPTIMIZER_SNAPSHOT_DIR, else
// <plugin-data>/data, else <runtime>/_backups/token-optimizer. The status line
// has no CLAUDE_PLUGIN_DATA, so mirror the quality-cache fan-out: check every
// candidate status-bar dir and keep the freshest cache file for this session.
function _statusBarDirs() {
  const dirs = [];
  const snap = String(process.env.TOKEN_OPTIMIZER_SNAPSHOT_DIR || '').trim();
  if (snap) dirs.push(path.join(snap, 'status-bar'));
  for (const v of [process.env.CLAUDE_PLUGIN_DATA, process.env.TOKEN_OPTIMIZER_PLUGIN_DATA]) {
    const p = String(v || '').trim();
    if (p) dirs.push(path.join(p, 'data', 'status-bar'));
  }
  try {
    const dataRoot = path.join(CLAUDE_HOME, 'plugins', 'data');
    for (const d of fs.readdirSync(dataRoot)) {
      if (d.includes('token-optimizer')) {
        dirs.push(path.join(dataRoot, d, 'data', 'status-bar'));
      }
    }
  } catch (e) {}
  dirs.push(path.join(CLAUDE_HOME, '_backups', 'token-optimizer', 'status-bar'));
  return dirs;
}

// Python twin of sanitize_session_id + _status_bar_key: strip unsafe chars,
// "unknown" under 6, and long ids are shortened with a sha256 suffix.
function _statusBarSessionKey(sessionId) {
  let sid = sessionId === null || sessionId === undefined ? '' : String(sessionId);
  sid = sid.replace(/[^a-zA-Z0-9_-]/g, '');
  if (sid.length < 6) sid = 'unknown';
  if (sid.length <= 100) return sid;
  const hash = crypto.createHash('sha256').update(sid, 'utf8').digest('hex').slice(0, 16);
  return sid.slice(0, 64) + '-' + hash;
}

// Cache files that can hold the headline in one status-bar dir. measure.py
// writes the shared 30-day figure to global.json (or global-pending-*.json when
// global.json is locked). The per-session <key>.json is the pre-upgrade layout,
// read only so the number shows before the first refresh after an upgrade.
function _statusBarCacheFiles(dir, key) {
  const files = [path.join(dir, 'global.json')];
  try {
    for (const name of fs.readdirSync(dir)) {
      if (name.startsWith('global-pending-') && name.endsWith('.json')) files.push(path.join(dir, name));
    }
  } catch (e) {}
  if (key && key !== 'unknown' && key !== 'global') files.push(path.join(dir, key + '.json'));
  return files;
}

// The freshest status-bar cache's savings_headline.display, or null.
// Freshness is decided on computed_at across all candidate files BEFORE
// reading display, so a newer "below threshold" cache correctly hides an
// older number that no longer applies.
function _statusBarFreshestCache(sessionId) {
  try {
    const key = _statusBarSessionKey(sessionId);
    let best = null, bestTs = -1;
    for (const dir of _statusBarDirs()) {
      for (const file of _statusBarCacheFiles(dir, key)) try {
        const raw = fs.readFileSync(file, 'utf8');
        const data = JSON.parse(raw);
        if (!data || typeof data !== 'object') continue;
        const ts = Number(data.computed_at);
        const tsOrMtime = Number.isFinite(ts) ? ts : fs.statSync(file).mtimeMs / 1000;
        if (tsOrMtime <= bestTs) continue;
        bestTs = tsOrMtime;
        best = data;
      } catch (e) {}
    }
    return best;
  } catch (e) {
    return null;
  }
}

function _statusBarHeadlineDisplay(sessionId, cache) {
  try {
    const best = cache || _statusBarFreshestCache(sessionId);
    const headline = (best && best.counted_headline && best.counted_headline.display != null)
      ? best.counted_headline : best && best.savings && best.savings.savings_headline;
    const display = headline && headline.display;
    if (display && typeof display === 'object' &&
        typeof display.short === 'string' && display.short) {
      return display;
    }
    return null;
  } catch (e) {
    return null;
  }
}

// Host parse (Claude Code 2.1.296 Dd/FOo): scientific notation and thousand
// separators first, then a decimal prefix. NaN or <= 0 is invalid and IGNORED
// (the next source applies). Mirrors measure.py _host_parse_int; shared vectors
// live in tests/fixtures/compact_window_env_vectors.json.
const _HOST_SCI = /^[+-]?(\d+(\.\d*)?|\.\d+)[eE][+-]?\d+$/;
const _HOST_GROUPED = /^[+-]?\d{1,3}([_,\u00A0\u202F ])\d{3}(?:\1\d{3})*$/;
function _hostParseInt(raw) {
  const text = String(raw).trim();
  if (text.length <= 32) {
    if (_HOST_SCI.test(text)) {
      const n = Number(text);
      return Number.isInteger(n) ? n : NaN;
    }
    if (_HOST_GROUPED.test(text)) return parseInt(text.replace(/[_,\u00A0\u202F ]/g, ''), 10);
  }
  return parseInt(text, 10);
}
function _parseCompactWindow(v) {
  if (v === null || v === undefined || typeof v === 'boolean') return null;
  if (typeof v === 'number') return Number.isFinite(v) && v > 0 ? Math.floor(v) : null;
  const n = _hostParseInt(v);
  return Number.isNaN(n) || n <= 0 ? null : n;
}
// ---- Effective compact window (JS twin of measure.py effective_compact_window) ----
// Where THIS session auto-compacts, so the fill bar divides by the window the
// user will actually hit. Precedence (code.claude.com/docs/en/model-config):
// env CLAUDE_CODE_AUTO_COMPACT_WINDOW > per-model modelSettings (/autocompact)
// > top-level autoCompactWindow. Explicit values clamp to 100000..1000000 and
// cap at the model window; CLAUDE_AUTOCOMPACT_PCT_OVERRIDE (1-99, may be a float) then scales it
// down (it can never raise it). With nothing set, current 1M models compact by
// Claude Code's own 400K window (2.1.334+, issue #396). Returns null when neither
// applies or the session is already past 400K: the host's own number then stands.
// Bedrock inference-profile ids are dot/colon-qualified
// ("us.anthropic.claude-haiku-4-5", "bedrock:claude-sonnet-4-5"): a leading
// chain of KNOWN provider/region tokens. Version dots ("gpt-4.1",
// "claude-3.5-sonnet") are never cut. Mirror of measure.py's
// _canonical_compact_model_id.
const _PROVIDER_PREFIX_RE = /^(?:(?:anthropic|openai|google|gemini|vertex|bedrock|openrouter|gateway|litellm|azure|aws|amazon|us|us-gov|eu|ap|apac|au|ca|cn|global|jp|sa|me|af|il)[.:])+/;
function _canonModelId(model) {
  let m = String(model || '').trim().toLowerCase();
  if (!m) return '';
  m = m.split('/').pop().replace(_PROVIDER_PREFIX_RE, '').replace('[1m]', '').trim().replace(/[-@]\d{8}$/, '');
  if (m && !m.startsWith('claude-')) m = 'claude-' + m;
  return m;
}
function _versionNumber(version) {
  const v = /^(\d+)\.(\d+)\.(\d+)/.exec(String(version || ''));
  return v ? v[1] * 1e6 + v[2] * 1e3 + Number(v[3]) : null;
}
// "400k" and "1M" count since Claude Code 2.1.304.
function _envCompactWindow(raw, version) {
  const m = /^\+?(\d+(?:\.\d+)?)([km])$/i.exec(String(raw ?? '').trim());
  if (!m || (_versionNumber(version) ?? 9e6) < 2001304) return _parseCompactWindow(raw);
  return Math.floor(Number(m[1]) * (m[2].toLowerCase() === 'k' ? 1e3 : 1e6)) || null;
}
function _reducedCompactWindow(modelId, modelWindow, settings, version, liveTokens) {
  try {
    if (!(modelWindow > 0)) return null;
    const envBlock = (settings && typeof settings.env === 'object' && settings.env) || {};
    const envVal = (name) => (process.env[name] !== undefined ? process.env[name] : envBlock[name]);
    const clamp = (n) => Math.max(100000, Math.min(1000000, n));
    const isOn = (name) => /^(1|true|yes|on)$/i.test(String(envVal(name) ?? '').trim());
    if (isOn('DISABLE_AUTO_COMPACT') || isOn('DISABLE_COMPACT') || (settings && settings.autoCompactEnabled === false)) return null;
    let tokens = null;
    let autoForModel = false;
    const fromEnv = _envCompactWindow(envVal('CLAUDE_CODE_AUTO_COMPACT_WINDOW'), version);
    if (fromEnv !== null) {
      tokens = clamp(fromEnv);
    } else {
      const ms = settings && settings.modelSettings;
      if (ms && typeof ms === 'object') {
        const raw = String(modelId || '').trim().toLowerCase();
        const canon = _canonModelId(modelId);
        const fam = /^(?:claude[-_])?(fable|mythos|opus|sonnet|haiku)/.exec(canon);
        const family = fam ? fam[1] : '';
        // Two passes: an exact/canonical id outranks a family alias regardless
        // of key order; the first matching key decides (a non-window value is
        // ignored like the host, not skipped to the next key).
        let matched = false;
        for (const kind of ['exact', 'family']) {
          for (const key of Object.keys(ms)) {
            const entry = ms[key];
            if (!entry || typeof entry !== 'object' || !('autoCompactWindow' in entry)) continue;
            const k = String(key).trim().toLowerCase();
            const hit = kind === 'exact'
              ? (k === raw || _canonModelId(k) === canon)
              : (family !== '' && k === family);
            if (!hit) continue;
            matched = true;
            // `/autocompact auto` is per model and means the tuned default: it
            // replaces the top-level value for this model (no fall-through).
            if (entry.autoCompactWindow === 'auto') { autoForModel = true; break; }
            const w = _parseCompactWindow(entry.autoCompactWindow);
            if (w !== null) tokens = clamp(w);
            break;
          }
          if (matched) break;
        }
      }
      if (tokens === null && settings && !autoForModel) {
        const top = _parseCompactWindow(settings.autoCompactWindow);
        if (top !== null) tokens = clamp(top);
      }
    }
    if (tokens !== null && tokens > modelWindow) tokens = modelWindow;
    // The host reads the percentage with parseFloat ("50.5" and "50%" count).
    const pct = parseFloat(String(envVal('CLAUDE_AUTOCOMPACT_PCT_OVERRIDE') ?? '').trim());
    if (Number.isFinite(pct) && pct >= 1 && pct < 100) {
      // With a percentage set, the default window is the full 1M (compacts at 967K).
      tokens = Math.floor((tokens === null ? Math.min(modelWindow, 967000) : tokens) * pct / 100);
    } else if (tokens === null && modelWindow >= 1000000 && liveTokens <= 400000 && _versionNumber(version) >= 2001334
        && /^claude-(?:fable|mythos|opus|sonnet|haiku)(?!-4-6)(?:-|$)/.test(_canonModelId(modelId))) {
      tokens = 400000;
    }
    return tokens !== null && tokens < modelWindow ? tokens : null;
  } catch (e) {
    return null;
  }
}

// ---- Prompt cache countdown ----
// Claude Code redraws this line on events and once at expires_at, not every
// minute, so "42m" would sit frozen and wrong while a session idles. Minutes
// are printed only when the user's statusLine has a refreshInterval of a minute
// or less; otherwise the expiry clock time, which stays true while frozen.
// Anything missing, malformed or contradictory renders nothing.
// TOKEN_OPTIMIZER_STATUS_CACHE=0 (or off/false) turns the segment off.
// Same parsing as the desktop bar's switchedOff().
function _switchedOff(name) {
  return ['0', 'false', 'off', 'no'].includes(String(process.env[name] ?? '').trim().toLowerCase());
}
const CACHE_TTL_S = { '5m': 300, '1h': 3600 };
function _cacheSegment(pc, settings, nowMs, slim) {
  if (_switchedOff('TOKEN_OPTIMIZER_STATUS_CACHE')) return null;
  if (!pc || typeof pc !== 'object') return null;
  const exp = pc.expires_at;
  const ttl = Object.prototype.hasOwnProperty.call(CACHE_TTL_S, pc.ttl) ? CACHE_TTL_S[pc.ttl] : null;
  if (typeof exp !== 'number' || !Number.isFinite(exp) || exp <= 0 || ttl === null) return null;
  const left = exp - nowMs / 1000;
  if (left > ttl + 5 || left < -86400) return null; // impossible or ancient
  if (left <= 0) return '\x1b[31mcache cold\x1b[0m';
  if (pc.warm !== true) return null; // says cold or nothing, but expires later
  if (slim && left >= 300) return null;
  // "low" is under 10 minutes of a 1-hour cache, under 2 of a 5-minute one.
  const low = left < (ttl === 3600 ? 600 : 120);
  const color = low ? '\x1b[33m' : '\x1b[38;5;245m';
  const every = settings && settings.statusLine && settings.statusLine.refreshInterval;
  let text;
  if (typeof every === 'number' && every > 0 && every <= 60) {
    text = left < 60 ? '<1m' : `${Math.floor(left / 60)}m`;
  } else {
    const d = new Date(exp * 1000);
    const h = d.getHours() % 12 || 12;
    // Hours and minutes are floored, so the line never promises extra time.
    text = `until ${h}:${String(d.getMinutes()).padStart(2, '0')}${d.getHours() >= 12 ? 'p' : 'a'}`;
  }
  return `${color}cache ${text}\x1b[0m`;
}

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  try {
    const data = JSON.parse(input);
    const model = data.model?.display_name || 'Claude';
    const dir = data.workspace?.current_dir || process.cwd();
    const remaining = data.context_window?.remaining_percentage;
    const usedPct = data.context_window?.used_percentage;
    const sessionId = data.session_id;
    // Account-global usage limits (Pro/Max only, populated after first API
    // response; each window may be independently absent). Handed only to the
    // status line, persisted nowhere else, so we bridge it to a sidecar file
    // for the VS Code companion (rate limits are account-wide, not per-session).
    const rateLimits = data.rate_limits || null;
    // A readable medium grey instead of ANSI faint (\x1b[2m), which renders too
    // low-contrast for secondary info like session time on most terminals.
    const DIM = '\x1b[38;5;245m';
    const RESET = '\x1b[0m';
    const SEP = ` ${DIM}|${RESET} `;

    let branch = '';
    try {
      const b = execFileSync('git', ['branch', '--show-current'], {
        cwd: dir,
        encoding: 'utf8',
        timeout: 200,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'ignore'],
      }).trim();
      if (b) branch = `${SEP}${DIM}(${b})${RESET}`;
    } catch (e) {}
    const gradeFor = (s) => s >= 90 ? 'S' : s >= 80 ? 'A' : s >= 70 ? 'B' : s >= 55 ? 'C' : s >= 40 ? 'D' : 'F';

    // Effort level: prefer the LIVE session value Claude Code now passes in the
    // statusline stdin (data.effort.level — reflects mid-session /effort changes,
    // values low/medium/high/xhigh/max). Fall back to settings.json effortLevel
    // for older Claude Code versions that don't send it (a session-only /effort
    // there won't show, but it's the best available). 'max' is short enough to
    // wear its own name.
    let effort = '';
    try {
      let level = data.effort?.level;
      if (!level) {
        const settingsPath = path.join(CLAUDE_HOME, 'settings.json');
        if (fs.existsSync(settingsPath)) {
          const settings = JSON.parse(fs.readFileSync(settingsPath, 'utf8'));
          level = settings.effortLevel;
        }
      }
      if (level) {
        const effortMap = { low: 'lo', medium: 'med', high: 'hi', xhigh: 'xhi' };
        const effortLabel = effortMap[level] || level;
        effort = `${SEP}${DIM}${effortLabel}${RESET}`;
      }
    } catch (e) {}

    // Cache directory (declared early, used by live-fill write and quality score read)
    const cacheDir = path.join(CLAUDE_HOME, 'token-optimizer');

    // Context window bar with degradation-aware colors
    // Fill bands: <50% green, 50-70% yellow, 70-80% orange, 80%+ red (blinking)
    let ctx = '';
    const hostUsed = usedPct != null
      ? Math.round(usedPct)
      : (remaining != null ? Math.max(0, Math.min(100, 100 - Math.round(remaining))) : null);

    // Fill on the window the session will actually compact at. When the user
    // shrank it (env / /autocompact / autoCompactWindow / PCT override), divide
    // the live token count by that window instead of the model window.
    const cw = data.context_window || {};
    const modelWindow = typeof cw.context_window_size === 'number' ? cw.context_window_size : null;
    const cu = cw.current_usage || null;
    const liveTokens = cu
      ? (Number(cu.input_tokens) || 0) + (Number(cu.cache_creation_input_tokens) || 0)
        + (Number(cu.cache_read_input_tokens) || 0)
      : (hostUsed != null && modelWindow ? Math.round(hostUsed / 100 * modelWindow) : null);
    let used = hostUsed;
    let settingsForWindow = null;
    try {
      const sp = path.join(CLAUDE_HOME, 'settings.json');
      if (fs.existsSync(sp)) settingsForWindow = JSON.parse(fs.readFileSync(sp, 'utf8'));
      const reduced = modelWindow
        ? _reducedCompactWindow(data.model && data.model.id, modelWindow, settingsForWindow, data.version, liveTokens)
        : null;
      if (reduced && liveTokens !== null && liveTokens >= 0) {
        used = Math.max(0, Math.min(100, Math.round(liveTokens / reduced * 100)));
      }
    } catch (e) {}

    // Sanitize session_id for safe use in filesystem paths
    const safeSessionId = sessionId ? sessionId.replace(/[^a-zA-Z0-9_-]/g, '') : null;

    if (used != null) {
      const clamped = Math.max(0, Math.min(100, used));
      const filled = Math.floor(clamped / 10);
      const bar = '█'.repeat(filled) + '░'.repeat(10 - filled);

      if (clamped < 50) {
        ctx = `${SEP}\x1b[32m${bar} ${clamped}%${RESET}`;
      } else if (clamped < 70) {
        ctx = `${SEP}\x1b[33m${bar} ${clamped}%${RESET}`;
      } else if (clamped < 80) {
        ctx = `${SEP}\x1b[38;5;208m${bar} ${clamped}%${RESET}`;
      } else {
        ctx = `${SEP}\x1b[5;31m${bar} ${clamped}%${RESET}`;
      }

      // Write live fill data for quality score to use (bridges statusline -> quality cache)
      try {
        // used_percentage stays the HOST's model-window fill (measure.py scales
        // it onto the effective compact window); context_tokens + window carry
        // the numerator so it can recompute exactly.
        const liveFillData = JSON.stringify({
          used_percentage: hostUsed != null ? Math.max(0, Math.min(100, hostUsed)) : Math.min(100, Math.round(liveTokens / modelWindow * 100)),
          context_tokens: liveTokens !== null && liveTokens > 0 ? liveTokens : undefined,
          context_window: modelWindow || undefined,
          timestamp: Date.now(),
          session_id: sessionId || null
        });
        // PID-scoped tmp so two concurrent terminals never write the same
        // temp file (which would corrupt one another's rename).
        const tmpPath = path.join(cacheDir, `.live-fill.${process.pid}.tmp`);
        fs.writeFileSync(tmpPath, liveFillData);
        fs.renameSync(tmpPath, path.join(cacheDir, 'live-fill.json'));
      } catch (e) {}
    }

    // ---- Write authoritative rate limits to a global sidecar ----
    // Bridges status-line-only data (used %, reset time) to disk so the VS Code
    // companion can show authoritative usage limits with no terminal of its own.
    // Account-global file (not per-session): rate limits are account-wide.
    const pickWindow = (w) => {
      if (!w || typeof w.used_percentage !== 'number' || !isFinite(w.used_percentage)) return null;
      return {
        used_percentage: Math.max(0, Math.min(100, w.used_percentage)),
        resets_at: typeof w.resets_at === 'number'
          ? w.resets_at
          : (typeof w.resets_at === 'string'
              ? (Math.floor(Date.parse(w.resets_at) / 1000) || null)
              : null)
      };
    };
    const fiveHour = rateLimits ? pickWindow(rateLimits.five_hour) : null;
    const sevenDay = rateLimits ? pickWindow(rateLimits.seven_day) : null;
    if (fiveHour || sevenDay) {
      try {
        const payload = JSON.stringify({
          five_hour: fiveHour,
          seven_day: sevenDay,
          timestamp: Date.now(),
          source: 'statusline'
        });
        const rlTmp = path.join(cacheDir, `.rate-limits.${process.pid}.tmp`);
        fs.writeFileSync(rlTmp, payload);
        fs.renameSync(rlTmp, path.join(cacheDir, 'rate-limits.json'));
      } catch (e) {}
    }

    // ---- Bridge the native prompt_cache object to a per-session sidecar ----
    // Claude Code v2.1.251+ includes prompt_cache (ttl, expires_at, warm, ...)
    // in the status-line input for MAIN conversations. measure.py status-bar
    // reads prompt-cache-<sid>.json and prefers it over the transcript guess
    // for the cache countdown and cache-cold warning. Older Claude Code sends
    // no such field and we simply write nothing.
    if (data.prompt_cache && typeof data.prompt_cache === 'object' && safeSessionId) {
      try {
        const pcTmp = path.join(cacheDir, `.prompt-cache.${process.pid}.tmp`);
        fs.writeFileSync(pcTmp, JSON.stringify({ ...data.prompt_cache, timestamp: Date.now() }));
        fs.renameSync(pcTmp, path.join(cacheDir, `prompt-cache-${safeSessionId}.json`));
      } catch (e) {}
    }

    // ---- Read quality cache ----
    // The hooks write the quality-cache under _STATE_BASE, which is
    // ${CLAUDE_PLUGIN_DATA}/token-optimizer (<claude home>/plugins/data/{id}/...)
    // when that env is set (the desktop plugin hook context), else <claude home>/
    // token-optimizer. The statusline runs WITHOUT CLAUDE_PLUGIN_DATA, so reading only
    // `cacheDir` (the claude-home fallback) missed the per-session cache the hooks
    // wrote under plugins/data -> ContextQ/Eff showed "--" for every desktop
    // plugin user. Search every candidate dir and take the freshest matching file.
    let q = null;
    try {
      if (safeSessionId) {
        const _candidates = [];
        if (process.env.CLAUDE_PLUGIN_DATA) {
          _candidates.push(path.join(process.env.CLAUDE_PLUGIN_DATA, 'token-optimizer'));
        }
        try {
          const _dataRoot = path.join(CLAUDE_HOME, 'plugins', 'data');
          for (const d of fs.readdirSync(_dataRoot)) {
            if (d.includes('token-optimizer')) {
              _candidates.push(path.join(_dataRoot, d, 'token-optimizer'));
            }
          }
        } catch (e) {}
        _candidates.push(cacheDir); // <claude home>/token-optimizer fallback (non-hook context)
        let _best = null, _bestMtime = -1;
        // The hooks name the file after the transcript, which need not be the
        // session id. The session id's own file wins when both exist (#377).
        const _stem = String(data.transcript_path || '').split(/[\\/]/).pop().replace(/\.jsonl$/, '');
        const _names = [safeSessionId];
        if (/^[A-Za-z0-9_-]{6,128}$/.test(_stem) && _stem !== safeSessionId) _names.push(_stem);
        for (const n of _names) for (const c of _best ? [] : _candidates) {
          try {
            const f = path.join(c, `quality-cache-${n}.json`);
            const st = fs.statSync(f);
            if (st.mtimeMs > _bestMtime) { _bestMtime = st.mtimeMs; _best = f; }
          } catch (e) {}
        }
        if (_best) {
          q = JSON.parse(fs.readFileSync(_best, 'utf8'));
          // Found under the transcript's name, it must be this very transcript:
          // two projects can hold files of one name.
          if (path.basename(_best) !== `quality-cache-${safeSessionId}.json`) {
            const _tp = String(data.transcript_path).replace(/\\/g, '/');
            const _hash = crypto.createHash('sha256').update(_tp).digest('hex').slice(0, 32);
            if (!q || q.transcript_hash !== _hash) q = null;
          }
        }
      }
    } catch (e) {}

    const cacheMatchesSession = q && typeof q.session_file === 'string' && safeSessionId && q.session_file.includes(safeSessionId);

    // ---- ROW 1: Core identity + context health ----
    // Staleness guard: the score is recomputed by hooks (PostToolUse is
    // throttled to ~2min). If the cache is older than 5 min the displayed score
    // may not reflect recent activity, so mark it (~ prefix + dim) rather than
    // showing a frozen score as if it were live.
    let stale = false;
    if (q) {
      // Absent or unparseable timestamp => unknown age => treat as stale, so a
      // cache written by an older plugin version can't show as live.
      const ts = q.timestamp ? new Date(q.timestamp).getTime() : NaN;
      if (isNaN(ts) || (Date.now() - ts) / 1000 > 300) stale = true;
    }
    let qScore = '';
    if (q) {
      const rh = q.resource_health != null ? q.resource_health : q.score;
      if (rh != null) {
        const score = Math.round(rh);
        const grade = q.resource_health_grade || q.grade || gradeFor(score);
        // Keep the score's value-color (green/yellow/orange/red) regardless of
        // staleness; the `~` prefix is the only stale indicator so the number
        // stays readable. (Dimming the whole score made it barely visible.)
        const tag = q.measured === false ? `Quality ~${score}` : `Quality ${stale ? '~' : ''}${grade} ${score}`;
        if (score >= 85) {
          qScore = `${SEP}\x1b[32m${tag}${RESET}`;
        } else if (score >= 75) {
          qScore = `${SEP}\x1b[33m${tag}${RESET}`;
        } else if (score >= 50) {
          qScore = `${SEP}\x1b[38;5;208m${tag}${RESET}`;
        } else {
          qScore = `${SEP}\x1b[31m${tag}${RESET}`;
        }
      }
    } else {
      qScore = `${SEP}${DIM}Quality --${RESET}`;
    }

    const dirname = path.basename(dir);
    // Row 1 as BARE segments (no baked-in SEP) so a narrow terminal can reflow them
    // across physical rows instead of the host clipping the overflow. The effort/
    // branch/ctx/qScore builders each prepend SEP, so strip that leading separator;
    // packRows re-inserts it between whatever segments land on the same row.
    const _stripLeadSep = s => (s && s.startsWith(SEP) ? s.slice(SEP.length) : s);
    const row1Segs = [
      `${DIM}${model}${RESET}`,
      _stripLeadSep(effort),
      `${DIM}${dirname}${RESET}`,
      _stripLeadSep(branch),
      _stripLeadSep(ctx),
      _stripLeadSep(qScore),
    ].filter(Boolean);

    // ---- ROW 2: Session details ----
    // The savings headline leads the row so packRows keeps it on the first
    // physical line when the terminal is narrow. It comes from the status-bar
    // cache (never a Python spawn) and is omitted entirely when the shared
    // headline's display is null.
    const row2Parts = [];
    const statusCache = _statusBarFreshestCache(sessionId);
    const savingsDisplay = _statusBarHeadlineDisplay(sessionId, statusCache);
    let savingsSeg = null;
    if (savingsDisplay && !_switchedOff('TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS')) {
      const label = `${savingsDisplay.short} ↗`;
      const url = typeof savingsDisplay.url === 'string' && savingsDisplay.url
        ? savingsDisplay.url : null;
      savingsSeg = (url && _supportsOsc8())
        ? `\x1b[32m\x1b]8;;${url}\x07${label}\x1b]8;;\x07${RESET}`
        : `\x1b[32m${label}${RESET}`;
      row2Parts.push(savingsSeg);
    }
    const nextShort = statusCache && statusCache.next_action && statusCache.next_action.short;
    if (typeof nextShort === 'string') {
      const clean = nextShort.replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '')
        .replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, '').replace(/[\x00-\x1f\x7f-\x9f]/g, '');
      const short = Array.from(clean).slice(0, 40).join('');
      if (short) row2Parts.push(`\x1b[33m${short}${RESET}`);
    }

    // U3: near-zero-cost "resumable checkpoint" existence signal.
    // When the SessionStart pointer fired (a relevance-cleared checkpoint
    // exists for this session), compact_restore wrote a per-session flag file
    // beside the quality cache. Show a compact ⤸resumable token in the
    // statusline UI ONLY -- this is never injected as additionalContext, so it
    // costs zero billed tokens (R2). Stale flags (>30 min) are ignored so the
    // signal does not outlive the resumable window.
    try {
      if (safeSessionId) {
        const flagPath = path.join(cacheDir, `resumable-${safeSessionId}.json`);
        if (fs.existsSync(flagPath)) {
          const flag = JSON.parse(fs.readFileSync(flagPath, 'utf8'));
          const ts = typeof flag.ts === 'number' ? flag.ts : NaN;
          if (isFinite(ts) && (Date.now() - ts) < (30 * 60 * 1000)) {
            row2Parts.push(`\x1b[36m⤸ resumable${RESET}`);
          }
        }
      }
    } catch (e) {}

    // Biggest drag: the actual signal pulling the score down — context fill,
    // compactions, or the dominant waste cause — computed upstream by weighted
    // deficit, not guessed from waste keys here.
    if (q && q.top_drag && q.top_drag.label) {
      row2Parts.push(`${DIM}Drag:${q.top_drag.label}${RESET}`);
    }

    // Fill warning
    if (q) {
      const fw = q.fill_warning;
      if (fw && fw.level) {
        if (fw.level === 'CRITICAL') {
          row2Parts.push(`\x1b[5;31mFill:${Math.round(fw.fill_pct)}%!${RESET}`);
        } else if (fw.level === 'WARNING') {
          row2Parts.push(`\x1b[33mFill:${Math.round(fw.fill_pct)}%${RESET}`);
        }
      }

      // Tool call fatigue warning
      const tcw = q.tool_call_warning;
      if (tcw && tcw.level === 'CRITICAL') {
        row2Parts.push(`\x1b[31mTools:${q.tool_calls}!${RESET}`);
      } else if (tcw && tcw.level === 'WARNING') {
        row2Parts.push(`\x1b[33mTools:${q.tool_calls}${RESET}`);
      }
    }

    // Compactions only when there were any: "Compacts:0" announced nothing.
    if (q) {
      const c = q.compactions;
      if (c != null && c > 0) {
        row2Parts.push(`${DIM}compacted ${c}×${RESET}`);
      }
    }

    // Session duration - ALWAYS shown when cache matches session
    if (cacheMatchesSession && q.session_start_ts > 0) {
      const elapsed = Math.floor((Date.now() / 1000) - q.session_start_ts);
      if (elapsed > 0 && elapsed < 604800) {
        const h = Math.floor(elapsed / 3600);
        const m = Math.floor((elapsed % 3600) / 60);
        const dur = h > 0 ? `${h}h${m}m` : `${m}m`;
        row2Parts.push(`${DIM}${dur}${RESET}`);
      }
    }

    // Active agents
    // stripAnsi must drop OSC sequences (\x1b]…\x07 / \x1b]…\x1b\\) as well as
    // CSI: the savings segment is an OSC 8 hyperlink whose raw bytes would
    // otherwise count toward the packed-row width.
    const stripAnsi = s => String(s)
      .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '')
      .replace(/\x1b\[[0-9;]*[a-zA-Z]/g, '').replace(/[\x00-\x1f]/g, '');
    if (cacheMatchesSession && q.active_agents && q.active_agents.length > 0) {
      const running = q.active_agents.filter(a => a.status === 'running');
      if (running.length > 0) {
        const agentParts = running.slice(0, 3).map(a => {
          const m = stripAnsi(a.model || '?');
          const desc = stripAnsi(a.description || '');
          let elapsed = '';
          if (a.start_time) {
            try {
              const secs = Math.floor((Date.now() - new Date(a.start_time).getTime()) / 1000);
              elapsed = secs >= 60 ? `${Math.floor(secs / 60)}m${secs % 60}s` : `${secs}s`;
            } catch (e) {}
          }
          return `\x1b[33m${m}\x1b[0m:${desc}${elapsed ? '(' + elapsed + ')' : ''}`;
        });
        row2Parts.push(`Agents: ${agentParts.join(' ')}`);
      }
    }

    // Prompt cache: right before the limits, from the payload already in hand.
    const _slim = (process.env.TOKEN_OPTIMIZER_STATUS_BAR_SIZE || '').trim().toLowerCase() === 'slim';
    let cacheSeg = null;
    try { cacheSeg = _cacheSegment(data.prompt_cache, settingsForWindow, Date.now(), _slim); } catch (e) {}
    if (cacheSeg) row2Parts.push(cacheSeg);

    // Usage limits row fragment (5h primary, 7d compact). Colored by pressure.
    const fmtReset = (epochSec) => {
      if (typeof epochSec !== 'number' || epochSec <= 0) return '';
      try {
        const d = new Date(epochSec * 1000);
        let h = d.getHours();
        const m = d.getMinutes();
        const ap = h >= 12 ? 'p' : 'a';
        h = h % 12; if (h === 0) h = 12;
        return ` ↺${h}:${String(m).padStart(2, '0')}${ap}`;
      } catch (e) { return ''; }
    };
    const limitColor = (pct) =>
      pct >= 90 ? '\x1b[5;31m' : pct >= 75 ? '\x1b[38;5;208m' : pct >= 50 ? '\x1b[33m' : '\x1b[32m';
    if (fiveHour) {
      const p = Math.ceil(fiveHour.used_percentage);
      row2Parts.push(`${limitColor(p)}5 hours ${p}%${fmtReset(fiveHour.resets_at)}${RESET}`);
    }
    if (sevenDay) {
      const p = Math.ceil(sevenDay.used_percentage);
      // Same pressure colours as the 5-hour window: a weekly limit near the
      // cap is the most important number on the line, not a dim footnote.
      row2Parts.push(`${limitColor(p)}week ${p}%${RESET}`);
    }

    // Responsive layout: when Claude Code exports COLUMNS (v2.1.153+), greedily pack
    // each row's segments into physical rows no wider than the terminal, so narrow
    // windows drop segments to the next line instead of the host clipping them.
    // COLUMNS unset (older Claude Code) -> the exact prior two-row output, byte-for-byte.
    const vlen = s => stripAnsi(s).length;   // visible width; SEP (" | ") is 3 cols
    const packRows = (segs, width) => {
      const rows = [];
      let cur = '';
      for (const seg of segs) {
        if (cur === '') { cur = seg; continue; }
        if (vlen(cur) + 3 + vlen(seg) <= width) cur += SEP + seg;
        else { rows.push(cur); cur = seg; }   // a lone over-wide segment still clips (unsplittable)
      }
      if (cur !== '') rows.push(cur);
      return rows;
    };
    const _cols = parseInt(process.env.COLUMNS, 10);
    const _width = Number.isFinite(_cols) && _cols > 4 ? _cols : null;
    // TOKEN_OPTIMIZER_STATUS_BAR_SIZE=slim: one line with the most important
    // fields (row 1), never wrapped, whatever COLUMNS says.
    if (_slim) {
      // Slim prints row 1 only, so the savings pill (and the cache when cold or
      // under 5 minutes) is appended there or it would never be seen.
      process.stdout.write(row1Segs.concat([savingsSeg, cacheSeg].filter(Boolean)).join(SEP));
    } else if (_width) {
      const rows = [...packRows(row1Segs, _width), ...packRows(row2Parts, _width)];
      process.stdout.write(rows.join('\n'));
    } else {
      // Row 2 can be legitimately empty (no savings display, no quality cache,
      // no limits): emit one line rather than a dangling blank second row.
      const row1Text = row1Segs.join(SEP);
      const row2Text = row2Parts.join(SEP);
      process.stdout.write(row2Text ? `${row1Text}\n${row2Text}` : row1Text);
    }
  } catch (e) {
    // Silent fail - never break the status line
  }
});
