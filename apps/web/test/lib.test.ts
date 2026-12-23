import { describe, expect, it } from 'vitest';
import { ApiError, toApiError } from '../src/api/client';
import { formatUsd, formatNano, parseNano, project } from '../src/lib/money';
import { diff, draftFrom, invalidFields, toUpdate } from '../src/lib/policy';
import { describeProblem } from '../src/lib/problems';
import { MAX_GROUPS, orderedTrace, sqlTrace } from '../src/lib/trace';

describe('money', () => {
  it('formats integer nano-USD without losing digits', () => {
    expect(formatUsd('0')).toBe('$0.00');
    expect(formatUsd('1')).toBe('$0.000000001');
    expect(formatUsd('1500000000')).toBe('$1.50');
    expect(formatUsd('9223372036854775807')).toBe('$9,223,372,036.854775807');
  });
  it('rounds decimal per-task values to the nearest nano-USD', () => {
    expect(parseNano('1234.5000000000000000000000000000')).toBe(1235n);
    expect(parseNano('1234.49')).toBe(1234n);
  });
  it('keeps unknown values unknown rather than zero', () => {
    expect(formatUsd(null)).toBe('unknown');
    expect(formatUsd('NaN')).toBe('unknown');
    expect(formatNano(null)).toBe('unknown');
    expect(project(null, '10')).toBeNull();
    expect(project('10', 'ten')).toBeNull();
    expect(project('9007199254740993', '3')).toBe(27021597764222979n);
  });
});

const statement = (fingerprint: string, operation: string, calls: number) => ({
  fingerprint: fingerprint.repeat(64),
  operation,
  calls,
});

describe('trace alignment', () => {
  it('lines up the shared query and marks where counts first differ', () => {
    const trace = sqlTrace(
      [statement('a', 'SELECT orders', 1)],
      [statement('b', 'SELECT order_items', 20), statement('a', 'SELECT orders', 1)],
    );
    expect(trace.groups.map((group) => [group.label, group.base, group.head])).toEqual([
      ['SELECT orders', 1, 1],
      ['SELECT order_items', 0, 20],
    ]);
    expect(trace.divergence).toEqual({ at: 1, group: 1 });
    expect([trace.baseTotal, trace.headTotal, trace.units]).toEqual([1, 21, 21]);
  });
  it('starts both excesses at the same point when the revisions ran different queries', () => {
    const trace = sqlTrace(
      [statement('a', 'SELECT orders', 1)],
      [statement('b', 'SELECT items', 100), statement('c', 'SELECT orders', 1)],
    );
    expect(trace.base.map((segment) => segment.start)).toEqual([0]);
    expect(trace.head[0]!.start).toBe(0);
    expect([trace.units, trace.divergence?.at]).toEqual([101, 0]);
  });
  it('has no divergence when both revisions ran the same counts', () => {
    const same = [statement('a', 'SELECT orders', 3)];
    expect(sqlTrace(same, same).divergence).toBeNull();
  });
  it('folds hundreds of queries into a bounded number of groups and keeps the totals', () => {
    const many = Array.from({ length: 400 }, (_, index) => ({
      fingerprint: String(index).padStart(64, '0'),
      operation: `SELECT t${index}`,
      calls: 2,
    }));
    const trace = sqlTrace([], many);
    expect(trace.groups.length).toBeLessThanOrEqual(MAX_GROUPS);
    expect(trace.headTotal).toBe(800);
    expect(trace.head.reduce((sum, segment) => sum + segment.count, 0)).toBe(800);
  });
  it('collapses consecutive model attempts into counted runs and finds the first extra one', () => {
    const trace = orderedTrace(['classify'], ['classify', 'classify', 'summarize']);
    expect(trace.head).toEqual([
      { group: 0, start: 0, count: 2 },
      { group: 1, start: 2, count: 1 },
    ]);
    expect(trace.divergence).toEqual({ at: 1, group: 0 });
  });
});

describe('problem mapping', () => {
  const problem = (status: number, code: string, detail = 'Server text.') => new ApiError(status, code, detail);
  it('gives each known code what happened and what to do', () => {
    expect(describeProblem(problem(401, 'unauthenticated')).signIn).toBe(true);
    expect(describeProblem(problem(404, 'run_not_found')).title).toContain('no access');
    expect(describeProblem(problem(503, 'database_unavailable')).retry).toBe(true);
    expect(describeProblem(problem(409, 'policy_version_stale')).action).toContain('draft');
  });
  it('falls back to the server text for unknown codes', () => {
    expect(describeProblem(problem(418, 'teapot', 'Short and stout.')).title).toBe('Short and stout.');
  });
  it('reads the retry delay from a 429', () => {
    const error = toApiError({ code: 'slow_down' }, new Response(null, { status: 429, headers: { 'Retry-After': '7' } }));
    expect(describeProblem(error).action).toContain('7 seconds');
  });
  it('survives a body that is not a problem document', () => {
    const error = toApiError('<html>', new Response('<html>', { status: 502, statusText: 'Bad Gateway' }));
    expect([error.code, error.detail]).toEqual(['http_502', 'Bad Gateway']);
  });
});

describe('policy diff', () => {
  const policy = {
    version: 2,
    enforcement: 'advisory' as const,
    artifact_retention_days: 14,
    document: {
      schema: 1,
      budgets: {
        'sql.select.count': { maximum: 3, minimum_increase: 2 },
        'inference.attempt.count': { maximum: 1, minimum_increase: 1 },
        'http.oracle.failures': { maximum: 0, minimum_increase: 1 },
      },
    },
  } as unknown as Parameters<typeof draftFrom>[0];
  it('lists only the changed settings', () => {
    const before = draftFrom(policy);
    const after = structuredClone(before);
    after.budgets['sql.select.count']!.maximum = '5';
    after.enforcement = 'enforced';
    expect(diff(before, after)).toEqual([
      { field: 'SQL reads maximum', from: '3', to: '5' },
      { field: 'Enforcement', from: 'advisory', to: 'enforced' },
    ]);
    expect(diff(before, before)).toEqual([]);
  });
  it('rejects values the server would refuse and sends a zero paid cap', () => {
    const draft = draftFrom(null);
    draft.budgets['sql.select.count']!.minimum_increase = '0';
    draft.retentionDays = '1.5';
    expect(invalidFields(draft)).toHaveLength(2);
    expect(toUpdate(draftFrom(policy), 'why').live_cap_nano_usd).toBe(0);
  });
});
