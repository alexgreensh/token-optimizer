import { test } from 'node:test'
import assert from 'node:assert/strict'
import { runsTrial, switchedOff, timeOptions } from '../../src/switches.ts'

test('switchedOff: only the off words switch a feature off', () => {
  for (const v of ['0', 'false', 'OFF', ' no ']) assert.equal(switchedOff(v), true, v)
  for (const v of [undefined, '', '1', 'on', 'slim']) assert.equal(switchedOff(v), false, String(v))
})

test('timeOptions: 24h and 12h force a clock, anything else (or unset) follows the locale', () => {
  for (const v of ['24h', '24', ' 24H ']) assert.deepEqual(timeOptions(v), { hourCycle: 'h23' }, v)
  for (const v of ['12h', '12', '12H']) assert.deepEqual(timeOptions(v), { hourCycle: 'h12' }, v)
  for (const v of [undefined, '', 'auto', '13h']) assert.deepEqual(timeOptions(v), {}, String(v))
})

test('runsTrial: a share above 0 and up to 1, or a paired job; anything else is no experiment', () => {
  for (const v of ['0.1', '1', ' .5 ', '1e-1', '1.0']) assert.equal(runsTrial(v, undefined), true, v)
  for (const v of [undefined, '', '0', '-0.1', '1.1', 'nan', 'inf', 'yes', '0x1', '1.2.3']) assert.equal(runsTrial(v, undefined), false, String(v))
  assert.equal(runsTrial(undefined, 'sample01'), true)
  assert.equal(runsTrial('0', ''), false)
})
