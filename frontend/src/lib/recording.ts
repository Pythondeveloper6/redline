/** The recorder's share of a load step (from the run summary's per-step `recording` block). */
export interface RecordingStat {
  seen: number
  kept: number
  dropped: number
  ms_per_request: number | null
  ratio: number | null
}

/** Warnings for one step: drops above 1% of the seen requests, and the recorder's own time above
 *  5% of the step's median request time (`medianMs`; skipped when there is none). */
export function recordingWarnings(r: RecordingStat, medianMs: number | null | undefined): string[] {
  const meanMs = medianMs
  const out: string[] = []
  if (r.seen > 0 && r.dropped / r.seen > 0.01) {
    out.push(`dropped ${((r.dropped / r.seen) * 100).toFixed(1)}% of traces (the store queue was full)`)
  }
  if (r.ms_per_request != null && meanMs != null && meanMs > 0 && r.ms_per_request > 0.05 * meanMs) {
    out.push(`recorder cost ${round(r.ms_per_request)} ms per request, ${Math.round((r.ms_per_request / meanMs) * 100)}% of the median request`)
  }
  return out
}

/** Display strings for one step's recording row. */
export function recordingRow(r: RecordingStat) {
  return {
    kept: r.kept > 0 ? `${r.kept} of ${r.seen}` : 'no sample', // plain digits: no locale digits
    ratio: r.ratio != null ? `${round(r.ratio)}×` : '–',
    ms: r.ms_per_request != null ? `${r.ms_per_request.toFixed(2)} ms` : '–',
    dropped: String(r.dropped),
  }
}

const round = (v: number) => (Math.abs(v) >= 10 ? Math.round(v).toString() : v.toFixed(2).replace(/\.?0+$/, ''))
