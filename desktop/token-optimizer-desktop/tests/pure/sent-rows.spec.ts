// Every hook that writes a row of the conversation first asks whether the row was already sent (hooks/sent-rows.ts).
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { test } from 'node:test'

const HOOKS = new URL('../../hooks/', import.meta.url)

/** The source of each `prompt.attachment` hook, up to the next hook or the end of its file. */
function rowHooks(source: string): string[] {
  return source.split(/(?=\bon\(')/).filter(part => part.startsWith("on('prompt.attachment'"))
}

test('no hook rewrites a row without asking whether it was sent', () => {
  const found = readdirSync(HOOKS).filter(name => /\.tsx?$/.test(name))
    .flatMap(name => rowHooks(readFileSync(new URL(name, HOOKS), 'utf8')).map(body => ({ name, asks: /await isSent\(\$/.test(body) })))
  assert.deepEqual(found.filter(hook => !hook.asks), [])
  assert.deepEqual(found.map(hook => hook.name).sort(), ['listing-trim.ts', 'register.tsx', 'skill-bodies.ts', 'skill-hold.ts'])
})

test('a hook that does not ask is seen', () => {
  const [one, two] = rowHooks("on('prompt.attachment', x, async () => { await isSent($) })\non('prompt.attachment', y, async () => next(e))")
  assert.match(one!, /isSent/)
  assert.doesNotMatch(two!, /isSent/)
})
