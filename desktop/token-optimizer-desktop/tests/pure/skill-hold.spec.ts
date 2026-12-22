import assert from 'node:assert/strict'
import { test } from 'node:test'
import { REFRESH_MS, hold, learn, parseListing, parsePolicy, shapeBook, type Book, type Policy } from '../../src/skill-hold.ts'

const HEAD = 'The following skills are available:\n\n'
const NOTE = '\n\nThis list is shortened to save room: a description that ends in … is cut there.'
const list = (rows: readonly string[], note = NOTE) => HEAD + rows.join('\n') + note
const long = (word: string) => Array.from({ length: 12 }, (_, i) => `${word}${i}`).join(' ')
const B = 'b'
/** What the person saw before: two descriptions cut, one dropped to its name, one whole. */
const BEFORE = ['- old: ' + long('old'), '- cut: ' + long('cut').slice(0, 20) + '…', '- used: ' + long('used').slice(0, 20) + '…', '- bare', '- whole: whole text']
const policy = (over: Partial<Policy> = {}): Policy => ({ mine: new Set(['old']), keep: new Set(['used']), ...over })
const book = (rows = BEFORE): Book => learn(null, list(rows), B, 0)!
/** The host's refill once `old` is a bare name. */
const REFILLED = ['- old', '- cut: ' + long('cut').slice(0, 45) + '…', BEFORE[2]!, '- bare', '- whole: whole text']

test('regrown text goes back to what was shown before, byte for byte', () => {
  assert.equal(hold(book(), list(REFILLED), B, policy()), list(['- old', ...BEFORE.slice(1)]))
})

test('a skill that had no description before loses the one it was handed', () => {
  assert.equal(hold(book(), list(['- old', ...BEFORE.slice(1, 3), '- bare: ' + long('x').slice(0, 30), BEFORE[4]!]), B, policy()), list(['- old', ...BEFORE.slice(1)]))
})

test('a skill in use keeps every word it was handed', () => {
  const rows = ['- old', BEFORE[1]!, '- used: ' + long('used').slice(0, 45) + '…', '- bare', BEFORE[4]!]
  assert.equal(hold(book(), list(rows), B, policy()), list(rows))
})

test('holding twice changes nothing more', () => {
  const once = hold(book(), list(REFILLED), B, policy())
  assert.equal(hold(book(), once, B, policy()), once)
})

test('the remark that explains the cut mark comes back with the cut text', () => {
  const full = ['- old', '- cut: ' + long('cut').slice(0, 45), BEFORE[2]!.replace('…', ''), '- bare', BEFORE[4]!]
  const held = hold(book(), list(full, ''), B, policy())
  assert.ok(held.includes(BEFORE[1]!) && held.endsWith(NOTE))
})

test('nothing is cut', async t => {
  const same = (name: string, b: Book | null, rows: readonly string[], budget = B, p = policy()) =>
    t.test(name, () => assert.equal(hold(b, list(rows), budget, p), list(rows)))
  await same('before anything was learned', null, REFILLED)
  await same('when the list size was changed', book(), REFILLED, 'other')
  await same('when the freed name is not ours', book(), REFILLED, B, policy({ mine: new Set(['else']) }))
  await same('when our name still has its text', book(), ['- old: ' + long('old'), REFILLED[1]!, ...BEFORE.slice(2)])
  await same('when the description was rewritten', book(), ['- old', '- cut: another text, longer than the first one was…', ...BEFORE.slice(2)])
  await same('when the list outgrew the one learned (a bigger window)', book(), ['- old', '- cut: ' + long('cut') + long('cut') + long('cut'), ...BEFORE.slice(2)])
  await same('before a line that only looks like an entry', book(), ['- old', REFILLED[1]!, '- a line of its description', ...BEFORE.slice(2)])
  await same('for a text with no entries', book(), [])
})

test('room the person made by removing a skill stays with the host', () => {
  const before = ['- gone: ' + long('gone'), ...BEFORE]
  assert.equal(hold(book(before), list(REFILLED), B, policy()), list(REFILLED))
})

test('room the host took from a skill it now shows shorter stays with the host', () => {
  const before = [BEFORE[0]!, BEFORE[1]!, '- faded: ' + long('faded').slice(0, 60) + '…']
  const now = ['- old', REFILLED[1]!, '- faded']
  assert.equal(hold(book(before), list(now), B, policy()), list(now))
})

test('names from the listing never reach the object prototype', () => {
  const rows = ['- constructor: x', '- __proto__: y', '- old']
  assert.equal(hold(book(), list(rows), B, policy()), list(rows))
})

test('learning', async t => {
  await t.test('a short addition never replaces a full listing', () => {
    const b = book()
    assert.equal(learn(b, list(['- new: n']), B, REFRESH_MS * 2), b)
  })
  await t.test('a shorter full listing replaces it only once it is old', () => {
    const b = book()
    assert.equal(learn(b, list(BEFORE.slice(1)), B, REFRESH_MS), b)
    assert.notEqual(learn(b, list(BEFORE.slice(1)), B, REFRESH_MS + 1), b)
  })
  await t.test('a longer one, or another list size, replaces it at once', () => {
    assert.equal(learn(book(), list([...BEFORE, '- more: m']), B, 1)!.at, 1)
    assert.equal(learn(book(), list(BEFORE.slice(1)), 'other', 1)!.budget, 'other')
  })
})

test('the book survives its own store and refuses a damaged one', () => {
  assert.deepEqual(shapeBook(JSON.parse(JSON.stringify(book()))), book())
  for (const bad of [null, 'x', {}, { ...book(), v: 2 }, { ...book(), seen: { a: [1] } }, { ...book(), seen: { a: [1, 1, 'x', 'odd'] } }]) assert.equal(shapeBook(bad), null)
})

test('the policy file: in force only with names of ours, damaged reads as none', () => {
  assert.equal(parsePolicy('{'), null)
  assert.equal(parsePolicy('null'), null)
  assert.equal(parsePolicy('{"owned_keys":[]}'), null)
  const p = parsePolicy('{"owned_keys":["a"],"pending_add_keys":["b"],"used_skills":["u",3],"recently_used_since_apply":["r"],"protected_skills":["p"],"ambiguous_skills":["q"]}')!
  assert.deepEqual([...p.mine, ...p.keep], ['a', 'b', 'u', 'r'])
})

test('a listing is put back together exactly', () => {
  const { entries, note } = parseListing(list(BEFORE))
  assert.equal(entries.length, 5)
  assert.equal(note, NOTE)
  assert.equal(parseListing('no entries').entries.length, 0)
})
