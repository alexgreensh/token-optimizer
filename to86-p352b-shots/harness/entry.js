import { createElement as h } from 'react'
import { createRoot } from 'react-dom/client'
import plugin from 'PLUGIN'
const registered = []
const store = new Map()
plugin.register({ storage: { get: (k, d) => (store.has(k) ? store.get(k) : (k === 'small' ? Boolean(window.__scenario.small) : d)), set: (k, v) => store.set(k, v), remove: () => {} }, os: { openExternal: async () => true }, rest: async () => ({ text: 'x' }), register: c => registered.push(c) })
const root = createRoot(document.getElementById('slot'))
root.render(registered.length ? registered[0].render() : h('p', { className: 'none' }, '(no bar registered)'))
setTimeout(() => { window.__ready = true }, 200)
