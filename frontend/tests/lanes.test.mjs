// Unit tests for the timeline lanes (one lane per thread): `npm test` (node --test).
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { groupLanes, laneOf } from '../src/lib/lanes.ts'

const span = (id, start, extra = {}) => ({
  id, parent_id: null, kind: 'custom', name: id, start_ms: start, duration_ms: 1, callsite: null,
  data: {}, ...extra,
})

test('spans without a thread label are the main lane', () => {
  assert.equal(laneOf(span('a', 0)), '')
  assert.equal(laneOf(span('b', 0, { data: { thread: 'ThreadPoolExecutor-0_1' } })), 'ThreadPoolExecutor-0_1')
})

test('three threads give three lanes, main first, then by first start', () => {
  const spans = [
    span('w2', 5, { data: { thread: 'pool-2' } }),
    span('main', 0),
    span('w1', 2, { data: { thread: 'pool-1' } }),
    span('w1b', 9, { data: { thread: 'pool-1' } }),
  ]
  const lanes = groupLanes(spans)
  assert.deepEqual(lanes.map(l => l.lane), ['', 'pool-1', 'pool-2'])
  assert.deepEqual(lanes[1].spans.map(s => s.id), ['w1', 'w1b'])
})

test('one lane only when nothing ran on a thread', () => {
  assert.deepEqual(groupLanes([span('a', 0), span('b', 1)]).map(l => l.lane), [''])
  assert.deepEqual(groupLanes([]), [])
})
