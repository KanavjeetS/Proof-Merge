import type { Schemas } from '../api/client';

export const METRICS: Record<string, string> = {
  'sql.select.count': 'SQL reads',
  'inference.attempt.count': 'Model attempts',
  'http.oracle.failures': 'Wrong responses',
};
export const metricName = (metric: string): string => METRICS[metric] ?? metric;

const REASONS: Record<string, string> = {
  budget_exceeded: 'Over budget in all three pairs',
  within_budget: 'Within budget',
  inconsistent_pairs: 'The three pairs disagreed',
  missing_pairs: 'Fewer than three complete pairs were recorded',
  no_observations: 'Nothing was recorded for this metric',
  no_required_checks: 'The workload requires no checks',
  baseline_failing: 'Base already answers wrongly, so the change cannot be judged',
  deadline_exceeded: 'The time limit was reached before every pair ran',
  superseded_comparison: 'A newer commit replaced this comparison',
  access_revoked: 'Access to the repository was revoked',
  runner_error: 'The runner failed',
  runner_shutdown: 'The runner shut down during the run',
  repository_requires_vm: 'Repository revisions require a VM. This runner has not been trusted for this repository.',
  fork_requires_vm: 'A fork revision requires VM isolation. No candidate code was run.',
  unsupported_revision: 'This revision uses a stack ProofMerge does not support',
  app_unavailable: 'The application did not start',
  cancel_requested: 'Cancelled on request',
  cancelled_by_user: 'Cancelled on request',
  lease_expired: 'The runner stopped reporting',
  cleanup_failed: 'The runner could not confirm cleanup',
  guest_timeout: 'The isolated guest timed out',
  guest_exited: 'The isolated guest stopped early',
  guest_protocol: 'The isolated guest sent an unreadable result',
};

/** Plain words for a reason code; an unknown code is shown as words rather than hidden. */
export function reasonText(code: string): string {
  return REASONS[code] ?? `${code.replace(/_/g, ' ')} (code ${code})`;
}

export const ACTIVE: ReadonlySet<string> = new Set(['queued', 'leased', 'running', 'analyzing']);

const STATES: Record<Schemas['RunSummary']['state'], string> = {
  queued: 'Queued',
  leased: 'Claimed by a runner',
  running: 'Running',
  analyzing: 'Analyzing',
  complete: 'Complete',
  failed: 'Run failed',
  cancelled: 'Cancelled',
  superseded: 'Superseded',
};
export const stateName = (state: Schemas['RunSummary']['state']): string => STATES[state];

export const CONCLUSIONS = { success: 'success', neutral: 'neutral', failure: 'failure', cancelled: 'cancelled' };

type Finding = Schemas['FindingSummary'];

export function findingSentence(finding: Pick<Finding, 'metric' | 'base' | 'head' | 'case'>): string {
  const { metric, base, head } = finding;
  const where = `on ${finding.case}`;
  if (metric === 'http.oracle.failures') return `Head answers wrongly ${where}`;
  if (base === null || head === null) return `${metricName(metric)} over budget ${where}`;
  if (metric === 'sql.select.count') {
    return `Head runs ${head} ${head === 1 ? 'read' : 'reads'} where base runs ${base} ${where}`;
  }
  if (metric === 'inference.attempt.count') {
    return `Head makes ${head} model ${head === 1 ? 'attempt' : 'attempts'} where base makes ${base} ${where}`;
  }
  return `Head measures ${head} where base measures ${base} ${where}`;
}

/** The finding that leads the page: a wrong answer first, then the server's impact order. */
export function leadFinding(findings: Finding[]): Finding | undefined {
  return findings.find((finding) => finding.metric === 'http.oracle.failures') ?? findings[0];
}

/** A pull request result that the server says GitHub no longer follows. */
export const withdrawn = (run: Pick<Schemas['RunSummary'], 'current' | 'pull_number'>): boolean =>
  !run.current && run.pull_number !== null;

/** One sentence from what the server decided. Never derives a verdict from measurements. */
export function headline(run: Schemas['RunDetail']): string {
  const coverage = run.coverage;
  if (withdrawn(run)) return `This result no longer applies to pull request #${run.pull_number}`;
  switch (run.state) {
    case 'queued':
    case 'leased':
    case 'running':
    case 'analyzing':
      return run.cancel_requested ? 'Cancelling this comparison' : `${stateName(run.state)}. No verdict yet`;
    case 'cancelled':
      return 'Cancelled. No verdict was produced';
    case 'superseded':
      return 'Superseded by a newer comparison';
    case 'failed':
      return 'The run failed, so the result is inconclusive';
    case 'complete':
      break;
  }
  if (run.verdict === 'fail') {
    const lead = leadFinding(run.findings);
    return lead ? findingSentence(lead) : 'Head fails its budget';
  }
  if (run.verdict === 'pass') {
    return coverage
      ? `Head is within budget: ${coverage.observed} of ${coverage.required} required checks observed`
      : 'Head is within budget';
  }
  if (run.verdict === 'inconclusive') {
    return coverage && coverage.observed < coverage.required
      ? `Inconclusive: ${coverage.required - coverage.observed} of ${coverage.required} required checks were not measured`
      : 'Inconclusive: the evidence does not support a pass or a fail';
  }
  return 'Complete, but no verdict was recorded';
}
