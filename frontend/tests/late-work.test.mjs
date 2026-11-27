// Render tests for the timeline lanes and the late thread work link: `npm test` (node --test).
// Components are loaded through Vite's SSR loader, so the tests use the same TSX transform as
// the build and render with react-dom/server.
import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import react from '@vitejs/plugin-react'
import { createServer } from 'vite'

const server = await createServer({
  configFile: false,
  root: fileURLToPath(new URL('..', import.meta.url)),
  plugins: [react()],
  logLevel: 'silent',
  appType: 'custom',
  server: { middlewareMode: true, hmr: false },
})
after(() => server.close())

const load = (path) => server.ssrLoadModule(path)

const span = (id, start, thread) => ({
  id, parent_id: null, kind: 'custom', name: id, start_ms: start, duration_ms: 50, callsite: null,
  data: thread ? { thread } : {},
})

test('a request that ran on three threads renders one lane header per thread', async () => {
  const { default: Waterfall } = await load('/src/components/Waterfall.tsx')
  const spans = [
    span('main', 0),
    span('pool-1-a', 5, 'pool-1'),
    span('pool-2-a', 5, 'pool-2'),
    span('pool-3-a', 10, 'pool-3'),
  ]
  const html = renderToStaticMarkup(
    createElement(Waterfall, { spans, total: 100, issueSpanIds: new Set(), onSelect: () => {} }),
  )
  assert.equal(html.split('aria-label="Thread lane ').length - 1, 4)
  for (const lane of ['Main thread', 'pool-1', 'pool-2', 'pool-3']) {
    assert.ok(html.includes(`aria-label="Thread lane ${lane}"`), `missing lane ${lane}`)
  }
})

test('a request with late thread work links to its job traces', async () => {
  const { LateWorkNotice } = await load('/src/components/LateThreadWork.tsx')
  const html = renderToStaticMarkup(
    createElement(
      MemoryRouter,
      null,
      createElement(LateWorkNotice, {
        count: 2,
        jobs: [{ id: 'job-1', path: 'thread:pool-1', duration_ms: 100 }],
      }),
    ),
  )
  assert.ok(html.includes('2 thread tasks'), 'the count is shown')
  assert.ok(html.includes('href="/requests/job-1"'), 'the job trace is linked')
  assert.ok(html.includes('thread:pool-1'))
})

test('late work with no stored job trace says so instead of linking', async () => {
  const { LateWorkNotice } = await load('/src/components/LateThreadWork.tsx')
  const html = renderToStaticMarkup(
    createElement(MemoryRouter, null, createElement(LateWorkNotice, { count: 1, jobs: [] })),
  )
  assert.ok(html.includes('1 thread task'))
  assert.ok(html.includes('No job trace was recorded'))
  assert.ok(!html.includes('href="/requests/'))
})
