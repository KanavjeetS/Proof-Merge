import type { Schemas } from '../api/client';
import { METRICS, metricName } from './words';

export interface Draft {
  budgets: Record<string, { maximum: string; minimum_increase: string }>;
  enforcement: Schemas['Policy']['enforcement'];
  retentionDays: string;
}

/** Version 1 defaults, used only to prefill the form when nothing has been approved. */
const DEFAULTS: Record<string, [number, number]> = {
  'sql.select.count': [3, 2],
  'inference.attempt.count': [1, 1],
  'http.oracle.failures': [0, 1],
};

export function draftFrom(policy: Schemas['Policy'] | null): Draft {
  const stored = (policy?.document['budgets'] ?? {}) as Record<string, { maximum?: unknown; minimum_increase?: unknown }>;
  const budgets: Draft['budgets'] = {};
  for (const metric of Object.keys(METRICS)) {
    const [maximum, increase] = DEFAULTS[metric]!;
    budgets[metric] = {
      maximum: String(stored[metric]?.maximum ?? maximum),
      minimum_increase: String(stored[metric]?.minimum_increase ?? increase),
    };
  }
  return {
    budgets,
    enforcement: policy?.enforcement ?? 'advisory',
    retentionDays: String(policy?.artifact_retention_days ?? 14),
  };
}

const whole = (value: string, min: number, max: number): boolean =>
  /^\d+$/.test(value) && Number(value) >= min && Number(value) <= max;

export function invalidFields(draft: Draft): string[] {
  const invalid: string[] = [];
  for (const [metric, limits] of Object.entries(draft.budgets)) {
    if (!whole(limits.maximum, 0, 1_000_000)) invalid.push(`${metricName(metric)} maximum`);
    if (!whole(limits.minimum_increase, 1, 1_000_000)) invalid.push(`${metricName(metric)} minimum increase`);
  }
  if (!whole(draft.retentionDays, 1, 90)) invalid.push('Retention days (1 to 90)');
  return invalid;
}

export function toUpdate(draft: Draft, reason: string): Schemas['UpdatePolicy'] {
  return {
    document: {
      schema: 1,
      budgets: Object.fromEntries(
        Object.entries(draft.budgets).map(([metric, limits]) => [
          metric,
          { maximum: Number(limits.maximum), minimum_increase: Number(limits.minimum_increase) },
        ]),
      ),
    },
    enforcement: draft.enforcement,
    live_cap_nano_usd: 0,
    artifact_retention_days: Number(draft.retentionDays),
    reason_code: reason,
  };
}

export interface Change {
  field: string;
  from: string;
  to: string;
}

function flatten(draft: Draft): [string, string][] {
  return [
    ...Object.entries(draft.budgets).flatMap(([metric, limits]): [string, string][] => [
      [`${metricName(metric)} maximum`, limits.maximum],
      [`${metricName(metric)} minimum increase`, limits.minimum_increase],
    ]),
    ['Enforcement', draft.enforcement],
    ['Retention days', draft.retentionDays],
  ];
}

export function diff(from: Draft, to: Draft): Change[] {
  const before = new Map(flatten(from));
  return flatten(to)
    .filter(([field, value]) => before.get(field) !== value)
    .map(([field, value]) => ({ field, from: before.get(field) ?? 'none', to: value }));
}
