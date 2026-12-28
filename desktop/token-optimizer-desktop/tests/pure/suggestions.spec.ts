import assert from 'node:assert/strict'
import { test } from 'node:test'
import { OWED_MAX, PAUSE_AFTER, PROBE_EVERY, emptyBook, isUsed, onAnswer, onBooked, onOffer, shapeBook, type Book } from '../../src/suggestions.ts'

const missed = (n: number, from: Book = emptyBook()): Book => Array.from({ length: n }).reduce<Book>(b => onAnswer(b, false), from)
const paused = missed(PAUSE_AFTER)

test('learning: every guess is made and nothing is owed', () => {
  const step = onOffer(missed(PAUSE_AFTER - 1), 's', 1)
  assert.equal(step.isMade, true)
  assert.deepEqual(step.book.owed, [])
})

test('the pause starts at exactly PAUSE_AFTER misses in a row, and one use starts the count again', () => {
  assert.equal(missed(PAUSE_AFTER - 1).isPaused, false)
  assert.equal(paused.isPaused, true)
  const again = onAnswer(missed(PAUSE_AFTER - 1), true)
  assert.equal(missed(PAUSE_AFTER - 1, again).isPaused, false)
})

test('paused: one offer in PROBE_EVERY is still made, the rest are owed once each', () => {
  let book = paused
  let made = 0
  for (let i = 0; i < PROBE_EVERY * 3; i++) {
    const step = onOffer(book, 's', i)
    book = step.book
    if (step.isMade) made += 1
  }
  assert.equal(made, 3)
  assert.equal(book.owed.length, PROBE_EVERY * 3 - 3)
})

test('a used probe brings every guess back; an unused one keeps the pause', () => {
  assert.equal(onAnswer(paused, true).isPaused, false)
  assert.equal(onOffer(onAnswer(paused, true), 's', 1).isMade, true)
  assert.equal(onAnswer(paused, false).isPaused, true)
})

test('used means taken as is, edited, or close; a prompt of their own is not', () => {
  for (const [guess, sent] of [['run the tests', 'run the tests'], ['run the tests', 'Run the tests please, only unit'], ['commit this', 'commit'], ['yes', 'yes'], ['הרץ את הבדיקות', 'הרץ את הבדיקות עכשיו'], ['👍', '👍']]) assert.equal(isUsed(guess!, sent!), true, `${guess} / ${sent}`)
  for (const [guess, sent] of [['run the tests', 'now update the docs'], ['commit this', 'why is the header blue'], ['👍', 'no']]) assert.equal(isUsed(guess!, sent!), false, `${guess} / ${sent}`)
})

test('booking drops only what was booked and keeps a skip added meanwhile', () => {
  const two = onOffer(onOffer(paused, 'a', 1).book, 'b', 2).book
  const batch = two.owed
  const later = onOffer(two, 'a', 3).book
  assert.deepEqual(onBooked(later, batch).owed, [{ sid: 'a', at: 3 }])
  assert.equal(onBooked(paused, batch), paused)
})

test('the owed list is bounded and a book survives the store', () => {
  let book = paused
  for (let i = 0; i < OWED_MAX * 2; i++) book = onOffer(book, 's', i).book
  assert.equal(book.owed.length, OWED_MAX)
  assert.deepEqual(shapeBook(JSON.parse(JSON.stringify(book))), book)
})

test('a damaged book reads as learning, never as paused', () => {
  for (const raw of [undefined, null, 7, [], { v: 2 }, { ...paused, misses: -1 }, { ...paused, owed: 'x' }, { ...paused, isPaused: 1 }]) assert.deepEqual(shapeBook(raw), emptyBook())
  assert.equal(shapeBook({ ...paused, misses: 2 }).isPaused, false)
  assert.deepEqual(shapeBook({ ...paused, owed: [{ sid: 1, at: 2 }, { sid: 'a', at: 2 }] }).owed, [{ sid: 'a', at: 2 }])
})
