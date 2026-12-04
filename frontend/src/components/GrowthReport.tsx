import { useRef, useState } from 'react'
import { ms, num } from '../lib/format'
import { type GrowthComparison, parseGrowthReport } from '../lib/growth'
import { Pill } from './ui'

const tone = { same: 'neutral', slower: 'bad', faster: 'good', noisy: 'warn', broken: 'bad', 'n/a': 'neutral' } as const
const reasons = new Map([['time', 'latency'], ['queries', 'query count'], ['cv', 'variable timings']])

function queries(value: number | null, samples: number) {
  if (value === null) return 'n/a'
  const count = samples === 1 ? '1 captured call' : `${num(samples)} captured calls`
  return <span title={count}>{num(value)} <span className="text-faint text-[11px]">({num(samples)} calls)</span></span>
}

export default function GrowthReport() {
  const input = useRef<HTMLInputElement>(null)
  const [report, setReport] = useState<{ name: string; rows: GrowthComparison[] } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reading, setReading] = useState(false)

  async function openFile(file: File | undefined) {
    if (!file) return
    setError(null)
    if (file.size > 10 * 1024 * 1024) {
      setError('Choose a growth report of 10 MiB or less.')
      return
    }
    setReading(true)
    try {
      setReport({ name: file.name, rows: parseGrowthReport(await file.text()) })
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setReading(false)
    }
  }

  return (
    <section className="card overflow-hidden" aria-labelledby="growth-report-title">
      <div className="p-3 flex flex-wrap items-center gap-2">
        <h2 id="growth-report-title" className="m-0 text-[13px] font-semibold flex-1">Data growth report</h2>
        <input ref={input} type="file" accept=".json,application/json" hidden onChange={event => {
          const file = event.currentTarget.files?.[0]
          event.currentTarget.value = ''
          void openFile(file)
        }} />
        <button className="btn" disabled={reading} onClick={() => input.current?.click()}>
          {reading ? 'Opening…' : 'Open growth report…'}
        </button>
        {report && <button className="btn btn-ghost" disabled={reading} onClick={() => { setReport(null); setError(null) }}>Clear report</button>}
        {!report && <p className="m-0 w-full text-muted">Open a JSON file from <code>redline check growth --json</code>.</p>}
        {report && <p className="m-0 w-full text-muted break-all" role="status">{report.name}</p>}
        {error && <p className="m-0 w-full text-bad" role="alert">{error}</p>}
      </div>
      {report && <div className="overflow-x-auto">
        <table className="w-full border-collapse text-[12.5px]" aria-label="Data growth comparisons">
          <thead className="border-y border-line bg-raised/50"><tr>
            <th scope="col" className="th">Request</th>
            <th scope="col" className="th">Dataset rows</th>
            <th scope="col" className="th">Median latency</th>
            <th scope="col" className="th">Median sampled queries</th>
            <th scope="col" className="th">Verdict</th>
          </tr></thead>
          <tbody>{report.rows.map(({ request, from_rows, to_rows, before, after, verdict, reason, note }, index) => (
            <tr key={index} className="border-b border-line last:border-0">
              <th scope="row" className="td text-left font-medium">{request}</th>
              <td className="td num">{num(from_rows)} → {num(to_rows)}</td>
              <td className="td num">{before.latency_ms === null ? 'n/a' : ms(before.latency_ms)} → {after.latency_ms === null ? 'n/a' : ms(after.latency_ms)}</td>
              <td className="td num">{queries(before.queries, before.query_samples)} → {queries(after.queries, after.query_samples)}</td>
              <td className="td"><Pill tone={tone[verdict]}>{verdict}</Pill>{(note || reason) && <span className="ml-2 text-muted">{note || (reason && (reasons.get(reason) ?? reason))}</span>}</td>
            </tr>
          ))}</tbody>
        </table>
      </div>}
    </section>
  )
}
