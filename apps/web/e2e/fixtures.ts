import type { Schemas } from '../src/api/client';

export const REPO = '11111111-1111-4111-8111-111111111111';
export const RUN = '22222222-2222-4222-8222-222222222222';
export const NEWER = '33333333-3333-4333-8333-333333333333';
export const KEY = 'orders-20:sql.select.count';
export const HOSTILE = '<img src=x onerror="window.__pwned=1">';

const sha = (letter: string) => letter.repeat(40);
const AT = '2026-12-20T10:15:00Z';

export const session = (role: Schemas['Repository']['role'] = 'owner'): Schemas['SessionView'] => ({
  user: { id: 7, login: 'reviewer' },
  csrf_token: 'test-csrf',
  repositories: [
    { id: REPO, full_name: 'acme/orders-api', role },
    { id: NEWER, full_name: 'acme/a-rather-long-repository-name-for-billing-services', role: 'reader' },
  ],
});

export const measurement = (over: Partial<Schemas['Measurement']> = {}): Schemas['Measurement'] => ({
  key: KEY, case: 'orders-20', metric: 'sql.select.count', unit: 'queries/request', base: 1, head: 21, delta: 20,
  relative_delta: 20, maximum: 3, minimum_increase: 2, sample_size: 3, required_sample_size: 3,
  base_samples: [1, 1, 1], head_samples: [21, 21, 21], breaches: 3, decision: 'fail', reason: 'budget_exceeded',
  confidence: 'reproduced_in_three_pairs', cause_status: 'hypothesis',
  source: { source: 'postgresql.log', version: '16', completeness: 'authoritative' }, input_size: 20, ...over,
});

export const run = (over: Partial<Schemas['RunDetail']> = {}): Schemas['RunDetail'] => ({
  id: RUN, repo_id: REPO, pull_number: 42, author: 'octocat', state: 'complete', cancel_requested: false,
  verdict: 'fail', reason_code: null, decision: { outcome: 'fail', exit_code: 1, check_conclusion: 'failure' },
  coverage: { required: 3, observed: 3 }, revisions: { mode: 'explicit', base: sha('a'), head: sha('b'), target: null },
  comparison_digest: 'c'.repeat(64), policy_version: 2, workload_key: 'reference-api', workload_version: 1,
  enforcement: 'enforced', attempt: 1, current: true, parent_run_id: null, superseded_by_run_id: null, created_at: AT,
  started_at: AT, finished_at: AT,
  measurements: [
    measurement(),
    measurement({ key: 'orders-1:sql.select.count', case: 'orders-1', head: 1, delta: 0, breaches: 0, decision: 'pass',
      reason: 'within_budget', cause_status: null }),
  ],
  missingness: [],
  findings: [{ key: KEY, case: 'orders-20', metric: 'sql.select.count', base: 1, head: 21, delta: 20,
    unit: 'queries/request', maximum: 3, cause_status: 'hypothesis' }],
  usage: null,
  artifacts: [{ key: 'evidence-1.json', size: 4096, digest: 'd'.repeat(64), expires_at: '2027-01-03T10:15:00Z', expired: false }],
  ...over,
});

const attempt = (pair: number, items: number): Schemas['Attempt'] => ({
  pair, http_status: 200, oracle: 'ok', duration_ms: 31, model: [],
  sql: [
    { fingerprint: '1'.repeat(64), operation: 'SELECT orders', calls: 1 },
    ...(items ? [{ fingerprint: '2'.repeat(64), operation: 'SELECT order_items', calls: items }] : []),
  ],
});

export const finding = (over: Partial<Schemas['FindingDetail']> = {}, items = 20): Schemas['FindingDetail'] => ({
  run_id: RUN,
  finding: {
    ...measurement(),
    head: items + 1,
    first_divergence: { pair: 1, operation: 'SELECT order_items', fingerprint: '2'.repeat(64), base: 0, head: items },
    interventions: [{ key: 'batch-items', kind: 'code', status: 'rejected', held_out_cases: ['orders-7'],
      intervened: 21, noop: 21, quality: 'pass' }],
  },
  evidence_status: 'available',
  attempts: { base: [1, 2, 3].map((pair) => attempt(pair, 0)), head: [1, 2, 3].map((pair) => attempt(pair, items)) },
  replay: { case: 'orders-20', base: sha('a'), head: sha('b'), workload_key: 'reference-api', workload_version: 1,
    comparison_digest: 'c'.repeat(64), command: 'proofmerge compare --demo --case orders-20' },
  ...over,
});

export const summary = (over: Partial<Schemas['RunSummary']> = {}): Schemas['RunSummary'] => ({
  id: RUN, pull_number: 42, author: 'octocat', base_sha: sha('a'), head_sha: sha('b'), state: 'complete',
  verdict: 'fail', reason_code: null, coverage: { required: 3, observed: 3 }, enforcement: 'enforced',
  created_at: AT, started_at: AT, finished_at: AT, attempt: 1, current: true, finding_count: 1, ...over,
});

export const runs: Schemas['RunPage'] = {
  items: [
    summary(),
    summary({ id: NEWER, verdict: 'inconclusive', reason_code: 'missing_pairs', coverage: { required: 3, observed: 1 }, finding_count: 0 }),
    summary({ id: REPO, state: 'superseded', verdict: null, coverage: null, enforcement: 'advisory', finding_count: 0, pull_number: null, author: null }),
  ],
  next_cursor: 'next-page',
};

export const policy = (version = 2, maximum = 3): Schemas['Policy'] => ({
  version, digest: 'e'.repeat(64), enforcement: 'advisory', live_cap_nano_usd: 0, artifact_retention_days: 14,
  created_by: 7, created_at: AT,
  document: { schema: 1, budgets: {
    'sql.select.count': { maximum, minimum_increase: 2 },
    'inference.attempt.count': { maximum: 1, minimum_increase: 1 },
    'http.oracle.failures': { maximum: 0, minimum_increase: 1 },
  } },
});

export const setup: Schemas['Setup'] = {
  installation: { ok: true, code: 'ready', remedy: null },
  policy: { ok: true, code: 'ready', remedy: null },
  workload: { ok: true, code: 'ready', remedy: null },
  runner: { ok: false, code: 'runner_offline', remedy: 'Start a runner with a current token and check that it can reach the gateway.' },
  runners: [{ name: 'runner-1', last_seen_at: AT, ok: false }],
};

export const workloads: Schemas['WorkloadList'] = {
  items: [{ id: NEWER, key: 'reference-api', version: 1, digest: 'f'.repeat(64), kind: 'bundled-lab', is_default: true,
    created_at: AT, cases: [{ key: 'orders-20', metrics: ['sql.select.count'], input_size: 20 }] }],
};

export const cost: Schemas['Cost'] = {
  repository: 'acme/orders-api', window_start: '2026-11-20T00:00:00Z', window_end: AT, runs_counted: 4,
  runs_excluded: 1, attempts: 24, attempts_with_usage: 24, known_usage_fraction: 1, successful_tasks: 12,
  total_nano_usd: '18000000', cost_per_successful_task_nano_usd: '1500000', models: { 'scripted-small-2026': 24 },
  provenance: 'simulated', priced_as_of: '2026-12-01',
};

export const audit: Schemas['AuditPage'] = {
  items: [
    { id: NEWER, created_at: AT, actor_kind: 'github_user', actor_github_user_id: 7, action: 'policy.approved', resource_id: REPO, reason_code: 'budget_change' },
    { id: RUN, created_at: AT, actor_kind: 'system', actor_github_user_id: null, action: 'run.created', resource_id: RUN, reason_code: 'pull_request' },
  ],
  next_cursor: null,
};
