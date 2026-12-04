import assert from 'node:assert/strict'
import { test } from 'node:test'
import { parseGrowthReport } from '../src/lib/growth.ts'

const small = { latency_ms: 6, queries: 0, query_samples: 8 }
const large = { latency_ms: 19, queries: null, query_samples: 0 }
const comparison = { request: 'GET /orders', from_rows: 100, to_rows: 1000, before: small, after: large, verdict: 'slower', reason: 'time' }

test('reads CLI growth comparisons and preserves missing query measurements', () => {
  assert.deepEqual(parseGrowthReport(JSON.stringify({ comparisons: [comparison] })), [comparison])
})

test('rejects malformed reports and invalid comparison values', () => {
  for (const input of [
    'not json',
    '{"requests":[]}',
    '{"comparisons":[]}',
    JSON.stringify({ comparisons: [{ ...comparison, to_rows: 100 }] }),
    JSON.stringify({ comparisons: [{ ...comparison, before: { ...small, queries: '0' } }] }),
    JSON.stringify({ comparisons: [{ ...comparison, verdict: 'unexpected' }] }),
  ]) {
    assert.throws(() => parseGrowthReport(input), /growth report/i)
  }
})
