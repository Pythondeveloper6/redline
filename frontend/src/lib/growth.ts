const verdicts = ['same', 'slower', 'faster', 'noisy', 'broken', 'n/a'] as const

interface Measurement {
  latency_ms: number | null
  queries: number | null
  query_samples: number
}

export interface GrowthComparison {
  request: string
  from_rows: number
  to_rows: number
  verdict: typeof verdicts[number]
  reason: string | null
  note?: string | null
  before: Measurement
  after: Measurement
}

const object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
const count = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const metric = (value: unknown): value is number | null =>
  value === null || (typeof value === 'number' && Number.isFinite(value) && value >= 0)

function measurement(value: unknown): value is Measurement {
  return object(value) && metric(value.latency_ms) && metric(value.queries) && count(value.query_samples)
}

function comparison(value: unknown): value is GrowthComparison {
  return object(value)
    && typeof value.request === 'string' && value.request.length > 0
    && count(value.from_rows) && count(value.to_rows) && value.from_rows < value.to_rows
    && verdicts.some(verdict => verdict === value.verdict)
    && (value.reason === null || typeof value.reason === 'string')
    && (value.note == null || typeof value.note === 'string')
    && measurement(value.before) && measurement(value.after)
}

export function parseGrowthReport(text: string): GrowthComparison[] {
  let doc: unknown
  try {
    doc = JSON.parse(text)
  } catch {
    throw new Error('The growth report must be valid JSON.')
  }
  if (!object(doc) || !Array.isArray(doc.comparisons) || !doc.comparisons.length || !doc.comparisons.every(comparison)) {
    throw new Error('Choose a growth report from redline check growth --json.')
  }
  return doc.comparisons
}
