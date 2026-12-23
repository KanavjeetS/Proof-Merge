import { useRef, useState } from 'react';
import { asApiError, type ApiError } from '../api/client';

/**
 * Run a mutation with an Idempotency-Key. A retry after a lost or failed response reuses the key, so the
 * server acts once; success or a refusal ends the attempt and the next one gets a new key.
 */
export function useAction<T>(run: (idempotencyKey: string) => Promise<T>) {
  const key = useRef<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const start = async (): Promise<T | undefined> => {
    key.current ??= crypto.randomUUID();
    setBusy(true);
    setError(null);
    try {
      const result = await run(key.current);
      key.current = null;
      return result;
    } catch (caught) {
      const failure = asApiError(caught);
      if (failure.status >= 400 && failure.status < 500 && failure.status !== 429) key.current = null;
      setError(failure);
      return undefined;
    } finally {
      setBusy(false);
    }
  };
  return { start, busy, error };
}
