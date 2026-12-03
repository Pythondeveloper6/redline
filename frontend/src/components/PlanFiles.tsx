import { type ReactNode, useRef, useState } from 'react'
import { type PlanChange, comparePlanFile } from '../lib/plan'
import type { ExplainResult } from '../types'
import { Pill } from './ui'

export default function PlanFiles({ result, spanId, children }: {
  result: ExplainResult
  spanId: string
  children?: ReactNode
}) {
  const input = useRef<HTMLInputElement>(null)
  const [comparison, setComparison] = useState<{ name: string; changes: PlanChange[] } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reading, setReading] = useState(false)

  function download() {
    const url = URL.createObjectURL(new Blob([JSON.stringify(result, null, 2) + '\n'], { type: 'application/json' }))
    const link = document.createElement('a')
    link.href = url
    link.download = `${spanId.replace(/[^\w.-]+/g, '-')}.explain.json`
    document.body.appendChild(link)
    link.click()
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  async function compareFile(file: File | undefined) {
    if (!file) return
    setError(null)
    setComparison(null)
    if (file.size > 10 * 1024 * 1024) {
      setError('Choose a plan file of 10 MiB or less.')
      return
    }
    setReading(true)
    try {
      setComparison({ name: file.name, changes: comparePlanFile(await file.text(), result) })
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setReading(false)
    }
  }

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <div className="text-[12px] font-semibold flex-1">Plan</div>
        <button className="btn" onClick={download}>Download EXPLAIN JSON</button>
        <button className="btn" onClick={() => input.current?.click()} disabled={reading}>
          {reading ? 'Comparing…' : 'Compare with baseline…'}
        </button>
        <input ref={input} type="file" accept=".json,application/json" hidden onChange={event => {
          const file = event.currentTarget.files?.[0]
          event.currentTarget.value = ''
          void compareFile(file)
        }} />
        {children}
      </div>
      {error && <p className="m-0 text-bad" role="alert">{error}</p>}
      {comparison && <div className="card overflow-hidden">
        <div className="p-2.5 flex flex-wrap items-center gap-2">
          <div className="flex-1 min-w-0 break-all" role="status">
            <Pill tone={comparison.changes.length ? 'warn' : 'good'}>
              {comparison.changes.length ? 'Plan changed' : 'Plan unchanged'}
            </Pill>
            <span className="ml-2 text-muted">{comparison.name}</span>
          </div>
          <button className="btn btn-ghost" disabled={reading} onClick={() => { setComparison(null); setError(null) }}>Clear comparison</button>
        </div>
        {comparison.changes.length > 0 && <div className="max-h-72 overflow-auto">
          <table className="w-full border-collapse text-[12px]" aria-label="Plan operator changes">
            <thead className="border-y border-line bg-raised/50"><tr>
              <th scope="col" className="th">Position</th>
              <th scope="col" className="th">Baseline operator</th>
              <th scope="col" className="th">Current operator</th>
            </tr></thead>
            <tbody>{comparison.changes.map(({ position, before, after }) => (
              <tr className="border-b border-line last:border-0" key={position}>
                <th scope="row" className="td text-left num">{position}</th>
                <td className="td mono !whitespace-normal break-words">{before ?? '—'}</td>
                <td className="td mono !whitespace-normal break-words">{after ?? '—'}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>}
      </div>}
    </>
  )
}
