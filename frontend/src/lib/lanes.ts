import type { Span } from '../types'

/** The lane a span belongs to: the thread it ran on (`data.thread`), or the main lane (``). */
export const laneOf = (s: Span): string => (typeof s.data?.thread === 'string' ? s.data.thread : '')

/** The spans grouped by lane. The main lane comes first, then the others by their first start. */
export function groupLanes(spans: Span[]): { lane: string; spans: Span[] }[] {
  const by = new Map<string, Span[]>()
  for (const s of spans) by.set(laneOf(s), [...(by.get(laneOf(s)) ?? []), s])
  const first = (list: Span[]) => Math.min(...list.map(s => s.start_ms))
  return [...by.entries()]
    .sort(([a, sa], [b, sb]) => (a === '' ? -1 : b === '' ? 1 : first(sa) - first(sb)))
    .map(([lane, list]) => ({ lane, spans: list }))
}
