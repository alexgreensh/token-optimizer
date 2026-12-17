import { test } from 'node:test'
import assert from 'node:assert/strict'

import { headline, headlineRoom, ROOMY_COLUMNS, WIDE_COLUMNS } from '../../src/size.ts'
import { sentence } from '../../src/ladder.ts'
import type { Snapshot } from '../../src/contracts.ts'
import { snap, withQuality, TZ } from './fixtures.ts'

const SAVED = { usd30d: 237, usdWeek: null, tokens30d: 1, display: { kind: '30d', short: 'short', long: '$237 saved in 30 days · long', url: null } } as unknown as Snapshot['savingsHeadline']
const head = (s: Snapshot, columns: number, show = true) => headline(sentence(s, TZ), s, columns, show)
const text = (s: Snapshot, columns: number) => head(s, columns).runs.map((r) => r.text).join('')

test('a calm band shows savings, spelled out only when wide', () => {
  const s = snap({ savingsHeadline: SAVED })
  assert.equal(text(s, WIDE_COLUMNS), '$237 saved in 30 days · long')
  assert.equal(text(s, WIDE_COLUMNS - 1), '$237 saved in 30 days')
})

test('with savings off the sentence stays', () => {
  assert.equal(head(snap({ savingsHeadline: SAVED }), 160, false).kind, 'say')
})

test('what the band is doing and its warnings win over savings', () => {
  assert.equal(text(snap({ busy: 'clean', savingsHeadline: SAVED }), 70), 'Cleaning up.')
  assert.equal(text(snap({ note: 'Cleaned up.', savingsHeadline: SAVED }), 160), 'Cleaned up.')
  assert.match(text(withQuality(snap({ savingsHeadline: SAVED }), { score: 60 }), 70), /Quality slipped/)
})

test('savings step down with the width: short, then the tiny words, then an ellipsis does the rest', () => {
  const s = snap({ savingsHeadline: SAVED })
  assert.equal(text(s, ROOMY_COLUMNS), '$237 saved in 30 days')
  assert.equal(text(s, 35), '$237 saved in 30 days')
  assert.equal(text(s, 34), '$237 saved · 30d')
  // Nothing fits: the shortest form, which the band truncates with an ellipsis.
  assert.equal(text(s, 12), '$237 saved · 30d')
})

test('the long line needs a wide band and the room for it', () => {
  const long = 'x'.repeat(200)
  const s = snap({ savingsHeadline: { ...SAVED!, display: { ...SAVED!.display!, long } } })
  assert.equal(text(s, WIDE_COLUMNS), '$237 saved in 30 days')
})

test('an unknown width keeps the short words and limits nothing', () => {
  assert.equal(headlineRoom(undefined), Infinity)
  assert.equal(headlineRoom(0), Infinity)
  assert.equal(headlineRoom(Number.NaN), Infinity)
  assert.equal(text(snap({ savingsHeadline: SAVED }), 0), '$237 saved in 30 days')
})
