const fs = require('node:fs')
const vm = require('node:vm')
const path = require('node:path')
const assert = require('node:assert/strict')
;(async () => {
  const code = fs.readFileSync(path.join(__dirname, '../desktop-plugins/token-optimizer-bar/plugin.js'), 'utf8')
  const state = []; let cursor = 0; let root; const calls = []
  let clock = { confidence: 'observed', estimated_until: 1 }
  const atom = initial => { let value = initial; return { get: () => value, set: next => { value = next } } }
  const session = atom('test-session'), profile = atom('default'), busy = atom({})
  const host = { state: { focusedUsage: atom(null), focusedSessionId: session, focusedStoredSessionId: atom('test-session'), focusedSessionProfile: profile, busyBySession: busy, model: atom('model'), gateway: atom('open') }, request: async (...args) => { calls.push(args); return { status: 'compressed' } }, notify: () => {}, notifyError: () => {} }
  const sandbox = vm.createContext({ console, Number, Date, Math, Boolean, window: { matchMedia: () => ({ matches: true }), setInterval: () => 1, clearInterval: () => {} } })
  const module = new vm.SourceTextModule(code, { context: sandbox })
  const mocks = {
    '@hermes/plugin-sdk': { COMPOSER_AREAS: { top: 'top' }, host, useValue: atom => atom.get(), useQuery: options => ({ data: options.queryKey.includes('cache-clock') ? { prompt_cache: clock } : {} }), gatewayActivationEpoch: () => 1, Popover: 'Popover', PopoverTrigger: 'PopoverTrigger', PopoverContent: 'PopoverContent' },
    react: { useState: initial => { const i = cursor++; if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial; return [state[i], v => { state[i] = typeof v === 'function' ? v(state[i]) : v }] }, useEffect: () => {} },
    'react/jsx-runtime': { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }) }
  }
  await module.link(name => new vm.SyntheticModule(Object.keys(mocks[name]), function () { for (const [k,v] of Object.entries(mocks[name])) this.setExport(k,v) }, { context: sandbox }))
  await module.evaluate()
  const { cacheClock, mayCompress, mascotFrame, Metric } = module.namespace
  assert.equal(typeof cacheClock, 'function', 'helpers must be imported from the whole module')
  const event = { confidence: 'declared', guaranteed_until: 100, estimated_until: 200 }
  assert.equal(cacheClock(null, 0).value, '—')
  assert.equal(cacheClock(event, 90000).value, '10s')
  assert.equal(cacheClock(event, 150000).value, '≤50s')
  assert.equal(cacheClock(event, 201000).value, 'Cold')
  assert.equal(cacheClock({ ...event, confidence: 'assumed' }, 201000).text, 'cache · estimated')
  assert.equal(cacheClock({ confidence: 'unknown' }, 0).value, '—')
  assert.equal(mayCompress('s1', 's1', false), true)
  assert.equal(mayCompress('s1', 's2', false), false)
  assert.equal(mayCompress('s1', 's1', true), false)
  assert.equal(mayCompress('', '', false), false)
  assert.equal(mascotFrame(0, false), 0)
  assert.equal(mascotFrame(9, false), 0)
  assert.equal(mascotFrame(1, true), 1)
  assert.equal(mascotFrame(9, true), 1)
  const chip = Metric({ value: '85', text: 'quality', grade: 'A', title: 'Quality', children: 'Quality explanation' })
  assert.equal(chip.type, 'Popover')
  assert.equal(chip.props.children[0].type, 'PopoverTrigger')
  assert.equal(chip.props.children[0].props.children.type, 'button')
  assert.equal(chip.props.children[1].type, 'PopoverContent')
  assert.equal(chip.props.children[1].props.side, 'top')
  assert.equal(chip.props.children[1].props.children, 'Quality explanation')
  const saved = {}; const opened = []
  const storage = { get: (key, fallback) => saved[key] ?? fallback, set: (key, value) => { saved[key] = value } }
  module.namespace.default.register({ register: entry => { root = entry.render }, storage, os: { openExternal: url => opened.push(url) } })
  const render = () => { cursor = 0; const element = root(); return element.type(element.props) }
  const buttons = node => !node || typeof node !== 'object' ? [] : [ ...(node.type === 'button' ? [node] : []), ...[].concat(node.props?.children || []).flatMap(buttons) ]
  const nodes = node => !node || typeof node !== 'object' ? [] : [node, ...[].concat(node.props?.children || []).flatMap(nodes)]
  assert.ok(nodes(render()).some(x => x.type === 'input' && x.props['aria-label'] === 'Dashboard port'), 'dashboard port is configurable')
  nodes(render()).find(x => x.type === 'input' && x.props['aria-label'] === 'Dashboard port').props.onChange({ target: { value: '33333' } })
  assert.equal(saved.dashboardPort, 33333)
  buttons(render()).find(x => x.props.children === 'Dashboard ↗').props.onClick()
  assert.equal(opened[0], 'http://127.0.0.1:33333/')
  nodes(render()).find(x => x.type === 'input' && x.props['aria-label'] === 'Dashboard port').props.onChange({ target: { value: '99999' } })
  assert.equal(buttons(render()).find(x => x.props.children === 'Dashboard ↗').props.disabled, true)
  assert.equal(saved.dashboardPort, 33333)
  const coldAction = buttons(render()).find(x => x.props.children === 'Clean up first')
  assert.ok(coldAction, 'cold cache offers explicit clean-up action')
  await coldAction.props.onClick()
  assert.equal(calls.length, 0, 'first click only requests confirmation')
  const confirm = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  assert.ok(confirm, 'confirmation is shown')
  await confirm.props.onClick()
  assert.equal(calls.length, 1)
  assert.equal(calls[0][0], 'session.compress')
  assert.equal(calls[0][1].session_id, 'test-session')
  assert.equal(calls[0][1].profile, 'default')
  await buttons(render()).find(x => x.props.children === 'Clean up').props.onClick()
  const changed = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  session.set('another-session')
  await changed.props.onClick()
  assert.equal(calls.length, 1, 'session change must prevent compaction')
  session.set('test-session')
  await buttons(render()).find(x => x.props.children === 'Clean up').props.onClick()
  const pending = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  busy.set({ 'test-session': true })
  await pending.props.onClick()
  assert.equal(calls.length, 1, 'busy session must prevent compaction')
  busy.set({})
  clock = null
  assert.ok(!buttons(render()).some(x => x.props.children === 'Clean up first'), 'unknown cache must not be presented as cold')
  clock = { confidence: 'observed', estimated_until: Date.now() / 1000 + 3600, guaranteed_until: Date.now() / 1000 + 1800 }
  assert.ok(!buttons(render()).some(x => x.props.children === 'Clean up first'), 'warm cache must not offer cold action')
  console.log('integration: explicit double-click and target passed')
})().catch(e => { console.error(e); process.exitCode = 1 })
