// Small calls on the host that more than one hooks file makes.
import type { EngineInterface } from 'claude-code'

const CAS_TRIES = 3

/** Applies `change` to the value stored at `key`, never losing another session's edit; the value it left, or null. */
export async function editStored<T>($: EngineInterface, key: string, shape: (raw: unknown) => T, change: (held: T) => T): Promise<T | null> {
  for (let i = 0; i < CAS_TRIES; i++) {
    const held = await $.store.get(key, { isVersioned: true })
    const value = shape(held.value)
    const next = change(value)
    if (next === value) return value
    if ((await $.store.set(key, next, { ifVersion: held.version })).isSet) return next
  }
  return null
}

export function toast($: EngineInterface, text: string): void {
  try {
    $.ui.toast(text)
  } catch {
    // A toast that cannot show is not worth failing a press over.
  }
}
