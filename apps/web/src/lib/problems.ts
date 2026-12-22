import type { ApiError } from '../api/client';

export interface ProblemText {
  title: string;
  action: string;
  retry: boolean;
  signIn: boolean;
}

type Entry = [title: string, action: string, retry?: boolean];

const gone = 'Check the address. If it is correct, ask a repository owner for access.';
const reload = 'Reload the page and try again.';

const BY_CODE: Record<string, Entry> = {
  unauthenticated: ['You are signed out', 'Sign in with GitHub to continue.'],
  insufficient_role: ['Your role does not allow this', 'Ask a repository owner for a higher role.'],
  csrf_failed: ['The request could not be verified', reload],
  repository_not_found: ['Repository not found, or you have no access', gone],
  run_not_found: ['Run not found, or you have no access', gone],
  finding_not_found: ['Finding not found', 'Open the run and choose a finding from its list.'],
  artifact_not_found: ['Artifact not found, or you have no access', gone],
  artifact_expired: ['The evidence has expired', 'Replay the run to record new evidence.'],
  artifact_unavailable: ['The stored evidence cannot be read right now', 'Try again shortly.', true],
  policy_not_found: ['No policy has been approved', 'An owner can approve one in settings.'],
  policy_not_approved: ['No policy has been approved', 'Ask a repository owner to approve a policy in settings.'],
  policy_version_stale: ['The policy changed while you were editing', 'Compare your draft with the latest version below.'],
  if_match_required: ['The policy version was not sent', reload],
  invalid_policy: ['The policy is not valid', 'Every limit must be a whole number; minimum increase is at least 1.'],
  live_traffic_unavailable: ['Live model traffic is not available', 'The paid-call cap must stay at 0.'],
  workload_missing: ['No default workload', 'Register a default workload for this repository, then try again.'],
  unknown_workload: ['That workload is not registered here', reload],
  run_finished: ['The run has already finished', 'Reload to see its result.'],
  run_not_finished: ['The run is still in progress', 'Wait for it to finish, or cancel it first.'],
  cancel_requested: ['Cancellation was already requested', 'Wait for the run to stop.'],
  idempotency_key_reused: ['This action was already sent with other values', reload],
  invalid_cursor: ['That page link is no longer valid', 'Start again from the first page.'],
  invalid_request: ['The server did not accept those values', 'Check the highlighted fields and try again.'],
  body_too_large: ['The request is too large', 'Shorten what you entered.'],
  database_unavailable: ['The database is unavailable', 'Try again shortly.', true],
  github_unavailable: ['GitHub did not respond', 'Try again in a minute.', true],
  oauth_not_configured: ['GitHub sign-in is not configured', 'Ask the server operator to set the GitHub OAuth settings.'],
  internal_error: ['The server could not complete the request', 'Try again. If it repeats, report the request ID.', true],
  network_error: ['The server could not be reached', 'Check your connection and try again.', true],
};

/** What happened and what to do, keyed by the problem document's code. */
export function describeProblem(error: ApiError): ProblemText {
  const signIn = error.status === 401;
  const known = BY_CODE[error.code];
  if (known) return { title: known[0], action: known[1], retry: known[2] ?? false, signIn };
  if (error.status === 429) {
    const wait = error.extra.retryAfter ? `Wait ${error.extra.retryAfter} seconds` : 'Wait a minute';
    return { title: 'Too many requests', action: `${wait}, then try again.`, retry: true, signIn };
  }
  const action: Record<number, string> = {
    401: 'Sign in with GitHub to continue.',
    403: 'Ask a repository owner for access.',
    404: gone,
    409: reload,
    412: reload,
    503: 'Try again shortly.',
  };
  return {
    title: error.detail,
    action: action[error.status] ?? 'Try again.',
    retry: error.status === 503 || error.status >= 500,
    signIn,
  };
}
