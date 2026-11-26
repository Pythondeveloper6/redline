// Unit tests for the recorder-cost helpers of a load run's summary: `npm test` (node --test).
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { recordingWarnings, recordingRow } from '../src/lib/recording.ts'

test('a clean step has no warning', () => {
  const r = { seen: 1000, kept: 1000, dropped: 0, ms_per_request: 0.02, ratio: 1 }
  assert.deepEqual(recordingWarnings(r, 20), [])
})

test('drops above 1% of the seen requests are flagged', () => {
  const r = { seen: 1000, kept: 1000, dropped: 30, ms_per_request: 0.02, ratio: 1 }
  const w = recordingWarnings(r, 20)
  assert.equal(w.length, 1)
  assert.match(w[0], /3(\.0)?% of traces/)
})

test('recorder time above 5% of the mean request time is flagged', () => {
  const r = { seen: 100, kept: 100, dropped: 0, ms_per_request: 2, ratio: 1 }
  const w = recordingWarnings(r, 20)
  assert.equal(w.length, 1)
  assert.match(w[0], /recorder cost 2 ms/)
})

test('no mean latency means no cost warning, drops are still reported', () => {
  const r = { seen: 100, kept: 100, dropped: 5, ms_per_request: 50, ratio: 1 }
  assert.equal(recordingWarnings(r, null).length, 1)
})

test('a step with nothing kept shows no sample instead of zero', () => {
  const r = { seen: 0, kept: 0, dropped: 0, ms_per_request: null, ratio: null }
  const row = recordingRow(r)
  assert.equal(row.kept, 'no sample')
  assert.equal(row.ratio, '–')
})

test('the row shows kept over seen and the sampling ratio', () => {
  const row = recordingRow({ seen: 200, kept: 50, dropped: 0, ms_per_request: 0.1, ratio: 4 })
  assert.equal(row.kept, '50 of 200')
  assert.equal(row.ratio, '4×')
  assert.equal(row.ms, '0.10 ms')
})
