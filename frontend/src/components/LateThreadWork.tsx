import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { call } from '../api'
import { ms } from '../lib/format'
import type { Page } from '../types'

/** A job trace started by thread work of the request: only what the notice shows. */
export interface LateJob { id: string; path: string; duration_ms: number }

/** The notice for a request whose thread tasks were still running when it ended. */
export function LateWorkNotice({ count, jobs, loading = false }: { count: number; jobs: LateJob[]; loading?: boolean }) {
  return (
    <div className="card p-4 space-y-2" aria-label="Late thread work">
      <h2 className="font-semibold">Work continued after the response</h2>
      <p>{count === 1 ? '1 thread task' : `${count} thread tasks`} started by this request {count === 1 ? 'was' : 'were'} still running when it ended.</p>
      {jobs.length > 0
        ? <ul className="space-y-1">{jobs.map(job => (
          <li key={job.id}><Link className="text-info" to={`/requests/${job.id}`}>{job.path}</Link> <span className="text-muted num">{ms(job.duration_ms)}</span></li>
        ))}</ul>
        : <p className="text-muted">{loading ? 'Looking for the job trace…' : 'No job trace was recorded for this work (it ran past the job time limit, or late jobs are off).'}</p>}
    </div>
  )
}

/** The late-work notice for a stored request: the job traces tagged with its id are fetched. */
export default function LateThreadWork({ traceId, count }: { traceId: string; count: number }) {
  const [jobs, setJobs] = useState<LateJob[] | null>(null)
  useEffect(() => {
    let alive = true
    call<Page>('GET', `./api/traces?tag=${encodeURIComponent(`parent_trace_id:${traceId}`)}&limit=20`)
      .then(page => { if (alive) setJobs(((page.items ?? []) as unknown as LateJob[]).filter(j => j.id)) })
      .catch(() => { if (alive) setJobs([]) })
    return () => { alive = false }
  }, [traceId])
  return <LateWorkNotice count={count} jobs={jobs ?? []} loading={jobs === null} />
}
