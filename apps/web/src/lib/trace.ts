import type { Schemas } from '../api/client';

export interface Group {
  label: string;
  fingerprint: string | null;
  base: number;
  head: number;
}

export interface Segment {
  group: number;
  start: number;
  count: number;
}

export interface Trace {
  groups: Group[];
  base: Segment[];
  head: Segment[];
  baseTotal: number;
  headTotal: number;
  /** Width of the axis in statements. */
  units: number;
  /** Offset of the first difference, and which group it falls in. */
  divergence: { at: number; group: number } | null;
}

export const MAX_GROUPS = 10;

/**
 * SQL evidence counts statements per normalized query and records no execution order, so the lanes are
 * aligned by count: the statements both revisions ran, then what each ran beyond that.
 */
export function sqlTrace(
  base: Schemas['Statement'][],
  head: Schemas['Statement'][],
  firstChanged?: string | null,
): Trace {
  const byKey = new Map<string, Group>();
  for (const [arm, rows] of [['base', base], ['head', head]] as const) {
    for (const row of rows) {
      const group = byKey.get(row.fingerprint)
        ?? { label: row.operation, fingerprint: row.fingerprint, base: 0, head: 0 };
      group[arm] += row.calls;
      byKey.set(row.fingerprint, group);
    }
  }
  const all = [...byKey.values()].sort(
    (a, b) => a.label.localeCompare(b.label) || a.fingerprint!.localeCompare(b.fingerprint!),
  );
  const same = all.filter((group) => group.base === group.head);
  const changed = all
    .filter((group) => group.base !== group.head)
    .sort((a, b) =>
      Number(b.fingerprint === firstChanged) - Number(a.fingerprint === firstChanged)
      || (b.head - b.base) - (a.head - a.base));
  const groups = [
    ...fold(same, MAX_GROUPS / 2, 'unchanged queries'),
    ...fold(changed, MAX_GROUPS, 'more changed queries'),
  ];

  // Both lanes start with what they have in common, so it lines up; each then continues with its excess.
  const trace = empty(groups);
  let shared = 0;
  groups.forEach((group, index) => {
    const common = Math.min(group.base, group.head);
    if (common) {
      trace.base.push({ group: index, start: shared, count: common });
      trace.head.push({ group: index, start: shared, count: common });
      shared += common;
    }
    trace.baseTotal += group.base;
    trace.headTotal += group.head;
  });
  for (const arm of ['base', 'head'] as const) {
    let offset = shared;
    groups.forEach((group, index) => {
      const excess = group[arm] - Math.min(group.base, group.head);
      if (excess) {
        trace[arm].push({ group: index, start: offset, count: excess });
        offset += excess;
      }
    });
    trace.units = Math.max(trace.units, offset);
  }
  const first = groups.findIndex((group) => group.base !== group.head);
  if (first >= 0) trace.divergence = { at: shared, group: first };
  return trace;
}

function fold(groups: Group[], limit: number, what: string): Group[] {
  if (groups.length <= limit) return groups;
  const rest = groups.slice(limit - 1);
  return [
    ...groups.slice(0, limit - 1),
    {
      label: `${rest.length} ${what}`,
      fingerprint: null,
      base: rest.reduce((sum, group) => sum + group.base, 0),
      head: rest.reduce((sum, group) => sum + group.head, 0),
    },
  ];
}

function empty(groups: Group[]): Trace {
  return { groups, base: [], head: [], baseTotal: 0, headTotal: 0, units: 0, divergence: null };
}

/** Model attempts are recorded in order, so lanes follow that order and repeats become counted runs. */
export function orderedTrace(base: string[], head: string[]): Trace {
  const labels = [...new Set([...base, ...head])];
  const groups = labels.map((label) => ({
    label,
    fingerprint: null,
    base: base.filter((item) => item === label).length,
    head: head.filter((item) => item === label).length,
  }));
  const trace = empty(groups);
  const runs = (items: string[]): Segment[] => {
    const segments: Segment[] = [];
    items.forEach((item, index) => {
      const group = labels.indexOf(item);
      const last = segments.at(-1);
      if (last && last.group === group) last.count += 1;
      else segments.push({ group, start: index, count: 1 });
    });
    return segments;
  };
  trace.base = runs(base);
  trace.head = runs(head);
  trace.baseTotal = base.length;
  trace.headTotal = head.length;
  trace.units = Math.max(base.length, head.length);
  for (let index = 0; index < trace.units; index += 1) {
    if (base[index] !== head[index]) {
      trace.divergence = { at: index, group: labels.indexOf((head[index] ?? base[index])!) };
      break;
    }
  }
  return trace;
}
