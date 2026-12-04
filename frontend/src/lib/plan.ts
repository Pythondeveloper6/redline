const baselineFormat = 'redline-query-plan-baseline'
const vendors = ['postgresql', 'mysql', 'sqlite', 'mssql']

interface Operator {
  label: string
  access: string
  children: Operator[]
}

export interface PlanChange {
  position: string
  before: string | null
  after: string | null
}

const object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value)

// Match the operator and index fields stored by redline check plan.
function accessDetail(vendor: string, detail: unknown): string {
  if (typeof detail !== 'string') return ''
  if (vendor === 'mssql') return detail
  const prefix = vendor === 'postgresql' ? 'Index Name: ' : vendor === 'mysql' ? 'key: ' : ''
  return prefix && detail.startsWith(prefix) ? detail.split('; ', 1)[0].slice(prefix.length) : ''
}

function operator(node: unknown, vendor: string, baseline: boolean): Operator {
  if (!object(node) || typeof node.label !== 'string' || !node.label || !Array.isArray(node.children)) {
    throw new Error('Each plan node needs a label and a children list.')
  }
  const access = baseline ? (node.access === undefined ? '' : node.access) : accessDetail(vendor, node.detail)
  if (typeof access !== 'string') throw new Error('Plan node access must be text.')
  return { label: node.label, access, children: node.children.map(child => operator(child, vendor, baseline)) }
}

function caption(node: Operator | undefined): string | null {
  return node ? node.label + (node.access ? ` [${node.access}]` : '') : null
}

export function comparePlanFile(text: string, current: { vendor: string; tree: unknown }): PlanChange[] {
  let doc: unknown
  try {
    doc = JSON.parse(text)
  } catch {
    throw new Error('The plan file must be valid JSON.')
  }
  if (!object(doc) || typeof doc.vendor !== 'string' || !vendors.includes(doc.vendor)) {
    throw new Error('Choose a Redline EXPLAIN JSON file or query-plan baseline.')
  }
  if (doc.vendor !== current.vendor) throw new Error('Both plans must use the same database vendor.')
  const baseline = doc.format === baselineFormat
  if (baseline && doc.version !== 1) throw new Error('This query-plan baseline version is unsupported.')
  const before = operator(doc.tree, doc.vendor, baseline)
  const after = operator(current.tree, current.vendor, false)
  const changes: PlanChange[] = []

  function compare(position: string, previous: Operator | undefined, next: Operator | undefined) {
    if (previous?.label !== next?.label || previous?.access !== next?.access) {
      changes.push({ position, before: caption(previous), after: caption(next) })
    }
    const length = Math.max(previous?.children.length ?? 0, next?.children.length ?? 0)
    for (let index = 0; index < length; index++) {
      compare(`${position}.${index + 1}`, previous?.children[index], next?.children[index])
    }
  }

  compare('1', before, after)
  return changes
}
