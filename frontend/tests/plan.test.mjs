import assert from 'node:assert/strict'
import { test } from 'node:test'
import { comparePlanFile } from '../src/lib/plan.ts'

const file = (doc) => JSON.stringify(doc)
const tree = (detail, extra = {}) => ({
  label: 'Index Scan on orders',
  detail,
  children: [],
  ...extra,
})

test('compares an EXPLAIN export using plan structure and selected indexes', () => {
  const vendor = 'postgresql'
  const baseline = file({ vendor, tree: tree('Index Name: orders_idx; Filter: paid', { cost: 1 }) })
  const current = { vendor, tree: tree('Index Name: orders_idx; Filter: pending', { cost: 50 }) }
  assert.deepEqual(comparePlanFile(baseline, current), [])

  current.tree.detail = 'Index Name: new_idx; Filter: pending'
  const [change] = comparePlanFile(baseline, current)
  assert.equal(change.position, '1')
  assert.match(change.before, /orders_idx/)
  assert.match(change.after, /new_idx/)
  assert.doesNotMatch(change.after, /pending/)
})

test('accepts a CLI baseline and shows newly added operators', () => {
  const vendor = 'sqlite'
  const baseline = file({ format: 'redline-query-plan-baseline', version: 1, vendor, tree: { label: 'QUERY PLAN', children: [] } })
  const result = comparePlanFile(baseline, { vendor, tree: tree('', { label: 'QUERY PLAN', children: [{ label: 'SCAN orders', children: [] }] }) })
  assert.deepEqual(result, [{ position: '1.1', before: null, after: 'SCAN orders' }])
})

test('rejects corrupt snapshots and vendor mismatches', () => {
  const current = { vendor: 'mysql', tree: tree('key: order_idx') }
  assert.throws(() => comparePlanFile('null', current), /plan/)
  assert.throws(() => comparePlanFile(file({ vendor: 'sqlite', tree: tree('') }), current), /same database vendor/)
  assert.throws(() => comparePlanFile(file({ vendor: 'mysql', tree: tree('', { children: [null] }) }), current), /plan node/)
})
