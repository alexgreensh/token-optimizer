import { useSyncExternalStore, createElement as h } from 'react'
import { createPortal } from 'react-dom'
const S = window.__scenario
export const COMPOSER_AREAS = S.noComposer ? undefined : { top: 'composer.top' }
function atom(v) { const ls = new Set(); return { get: () => v, set: n => { v = n; ls.forEach(f => f()) }, listen: f => { ls.add(f); return () => ls.delete(f) } } }
const st = S.state
const state = { focusedUsage: atom(st.usage), focusedSessionId: atom('rt-1'), focusedStoredSessionId: atom('stored-1'), busyBySession: atom(st.busy ? { 'rt-1': true } : {}), focusedSessionProfile: atom('default'), gateway: atom(st.gateway || 'open'), model: atom('claude-sonnet-4-5'), profile: atom('default') }
if (S.dropAtom) delete state[S.dropAtom]
export const host = { state, request: async () => ({ prompt_cache: st.cache }), notify: () => {}, notifyError: () => {}, composer: S.noComposerApi ? undefined : { insertText: async () => true } }
export function useValue(a) { return useSyncExternalStore(a.listen, a.get) }
export function useQuery(opts) {
  if (opts.enabled === false) return { data: undefined, isError: false }
  if (opts.queryKey[1] === 'cache-clock') return { data: { prompt_cache: st.cache }, isError: false }
  return { data: st.status, isError: Boolean(st.isError) }
}
export function gatewayActivationEpoch() { return 1 }
export function Popover({ children }) { return h('span', { style: { position: 'relative', display: 'inline-flex' } }, children) }
export function PopoverTrigger({ children }) { return children }
export function PopoverContent({ children, style, ...rest }) {
  if (S.open !== rest['aria-label']) return null
  // Hermes's Popover (Radix) portals out of the bar; this stand-in portals into a layer above the composer.
  return createPortal(h('div', { role: 'dialog', 'aria-label': rest['aria-label'], style: { ...style, marginLeft: rest.align === 'end' ? 'auto' : 0, padding: '10px 12px', borderRadius: 10, background: 'var(--popover-bg)', color: 'var(--ui-text-primary)', border: '1px solid var(--ui-stroke-secondary)', boxShadow: '0 8px 24px rgba(0,0,0,.18)', whiteSpace: 'normal' } }, children), document.getElementById('layer'))
}
