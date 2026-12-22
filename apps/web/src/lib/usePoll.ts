import { useCallback, useEffect, useRef, useState } from 'react';
import { asApiError, type ApiError } from '../api/client';

export const INTERVAL = 5_000;
export const HIDDEN_INTERVAL = 60_000;
export const MAX_BACKOFF = 60_000;

export interface Fetched<T> {
  /** Absent when the server answered 304 Not Modified. */
  data?: T;
  etag: string | null;
}

export interface Polled<T> {
  data: T | null;
  error: ApiError | null;
  updatedAt: number | null;
  refresh: () => void;
}

const FINAL = new Set([401, 403, 404, 422]);

/** Load a resource, then keep it fresh with conditional requests until it is done. Done data is checked again on return to the tab. */
export function usePoll<T>(
  key: string,
  load: (etag: string | null, signal: AbortSignal) => Promise<Fetched<T>>,
  isDone: (data: T) => boolean,
): Polled<T> {
  const [state, setState] = useState<{ key: string; data: T | null; error: ApiError | null; updatedAt: number | null }>(
    { key, data: null, error: null, updatedAt: null },
  );
  const callbacks = useRef({ load, isDone });
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    callbacks.current = { load, isDone };
  });

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let etag: string | null = null;
    let data: T | null = null;
    let failures = 0;
    let busy = false;
    let done = false;
    let refused = false;

    const schedule = (delay: number) => {
      clearTimeout(timer);
      timer = setTimeout(() => void tick(), delay);
    };
    const tick = async (): Promise<void> => {
      if (busy) return;
      busy = true;
      try {
        const result = await callbacks.current.load(etag, controller.signal);
        if (controller.signal.aborted) return;
        failures = 0;
        etag = result.etag ?? etag;
        if (result.data !== undefined) data = result.data;
        setState({ key, data, error: null, updatedAt: Date.now() });
        done = data !== null && callbacks.current.isDone(data);
      } catch (caught) {
        if (controller.signal.aborted) return;
        failures += 1;
        const error = asApiError(caught);
        refused = FINAL.has(error.status);
        setState((previous) => ({
          key,
          data: previous.key === key && !refused ? previous.data : null,
          error,
          updatedAt: previous.key === key ? previous.updatedAt : null,
        }));
      } finally {
        busy = false;
      }
      if (refused || (done && !failures) || controller.signal.aborted) return;
      const delay = failures ? Math.min(INTERVAL * 2 ** failures, MAX_BACKOFF) : INTERVAL;
      schedule(document.hidden ? Math.max(delay, HIDDEN_INTERVAL) : delay);
    };
    const onVisibility = () => {
      if (refused || busy) return;
      if (!document.hidden) schedule(0);
      else if (!done) schedule(HIDDEN_INTERVAL);
    };

    document.addEventListener('visibilitychange', onVisibility);
    void tick();
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [key, generation]);

  const refresh = useCallback(() => setGeneration((value) => value + 1), []);
  const current = state.key === key ? state : { data: null, error: null, updatedAt: null };
  return { data: current.data, error: current.error, updatedAt: current.updatedAt, refresh };
}
