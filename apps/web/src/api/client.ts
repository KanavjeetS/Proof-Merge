import createClient from 'openapi-fetch';
import type { components, paths } from './schema';

export type Schemas = components['schemas'];

export const api = createClient<paths>({
  baseUrl: typeof window === 'undefined' ? '' : window.location.origin,
  fetch: (request) => fetch(request),
});

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    readonly detail: string,
    readonly extra: {
      traceId?: string | undefined;
      currentVersion?: number | undefined;
      retryAfter?: number | undefined;
    } = {},
  ) {
    super(detail);
    this.name = 'ApiError';
  }
}

export function toApiError(body: unknown, response: Response): ApiError {
  const problem = (typeof body === 'object' && body !== null ? body : {}) as Partial<Schemas['ProblemBody']>;
  const retry = Number(response.headers.get('retry-after'));
  return new ApiError(
    response.status,
    typeof problem.code === 'string' ? problem.code : `http_${response.status}`,
    typeof problem.detail === 'string' ? problem.detail : response.statusText || 'The request failed.',
    {
      traceId: problem.trace_id,
      currentVersion: problem.current_version ?? undefined,
      retryAfter: Number.isFinite(retry) && retry > 0 ? retry : undefined,
    },
  );
}

/** Turn any failure, including a dropped connection, into an ApiError. */
export function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) return error;
  return new ApiError(0, 'network_error', 'The server could not be reached.');
}

let onSignedOut = (): void => {};
export function setSignedOutHandler(handler: () => void): void {
  onSignedOut = handler;
}

api.use({
  onResponse({ response }) {
    if (response.status === 401) onSignedOut();
    return undefined;
  },
});

/** Return the body of a successful call, or throw the problem the server described. */
export async function unwrap<T>(call: Promise<{ data?: T; error?: unknown; response: Response }>): Promise<T> {
  const { data, error, response } = await call;
  if (!response.ok) throw toApiError(error, response);
  return data as T;
}
