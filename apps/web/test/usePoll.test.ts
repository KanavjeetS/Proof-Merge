// @vitest-environment jsdom
// The hook is driven with fake timers; each response is scripted.
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../src/api/client';
import { HIDDEN_INTERVAL, INTERVAL, usePoll, type Fetched } from '../src/lib/usePoll';

type State = { state: string };
const done = (data: State) => data.state === 'complete';
const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
let hidden = false;

beforeEach(() => {
  vi.useFakeTimers();
  hidden = false;
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function script(...responses: (Fetched<State> | Error)[]) {
  return vi.fn(async (etag: string | null, signal: AbortSignal): Promise<Fetched<State>> => {
    void etag;
    void signal;
    const next = responses.length > 1 ? responses.shift()! : responses[0]!;
    if (next instanceof Error) throw next;
    return next;
  });
}

describe('usePoll', () => {
  it('sends the entity tag, keeps data on 304 and stops at a terminal state', async () => {
    const load = script(
      { data: { state: 'running' }, etag: '"1"' },
      { etag: '"1"' },
      { data: { state: 'complete' }, etag: '"2"' },
    );
    const hook = renderHook(() => usePoll('a', load, done));
    await advance(0);
    expect(hook.result.current.data?.state).toBe('running');
    await advance(INTERVAL);
    expect(load.mock.calls[1]![0]).toBe('"1"');
    expect(hook.result.current.data?.state).toBe('running');
    await advance(INTERVAL);
    expect(hook.result.current.data?.state).toBe('complete');
    await advance(INTERVAL * 10);
    expect(load).toHaveBeenCalledTimes(3);
  });

  it('slows down while the tab is hidden and resumes when it returns', async () => {
    const load = script({ data: { state: 'running' }, etag: null });
    hidden = true;
    renderHook(() => usePoll('a', load, done));
    await advance(INTERVAL * 3);
    expect(load).toHaveBeenCalledTimes(1);
    await advance(HIDDEN_INTERVAL);
    expect(load).toHaveBeenCalledTimes(2);
    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    await advance(0);
    expect(load).toHaveBeenCalledTimes(3);
  });

  it('checks finished data once more on every return to the tab', async () => {
    const load = script({ data: { state: 'complete' }, etag: '"1"' });
    renderHook(() => usePoll('a', load, done));
    await advance(INTERVAL * 10);
    expect(load).toHaveBeenCalledTimes(1);
    hidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
    await advance(HIDDEN_INTERVAL * 2);
    expect(load).toHaveBeenCalledTimes(1);
    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    await advance(INTERVAL * 10);
    expect(load).toHaveBeenCalledTimes(2);
    expect(load.mock.calls[1]![0]).toBe('"1"');
  });

  it('backs off after errors and keeps the last good data', async () => {
    const load = script({ data: { state: 'running' }, etag: null }, new ApiError(503, 'database_unavailable', 'x'));
    const hook = renderHook(() => usePoll('a', load, done));
    await advance(0);
    await advance(INTERVAL);
    expect(hook.result.current.error?.code).toBe('database_unavailable');
    expect(hook.result.current.data?.state).toBe('running');
    await advance(INTERVAL);
    expect(load).toHaveBeenCalledTimes(2);
    await advance(INTERVAL);
    expect(load).toHaveBeenCalledTimes(3);
  });

  it('stops and drops data when access is lost', async () => {
    const load = script({ data: { state: 'running' }, etag: null }, new ApiError(404, 'run_not_found', 'x'));
    const hook = renderHook(() => usePoll('a', load, done));
    await advance(0);
    await advance(INTERVAL);
    expect(hook.result.current.data).toBeNull();
    await advance(INTERVAL * 20);
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('aborts the request in flight on unmount', async () => {
    let signal: AbortSignal | undefined;
    const load = vi.fn((_etag: string | null, value: AbortSignal) => {
      signal = value;
      return new Promise<Fetched<State>>(() => {});
    });
    const hook = renderHook(() => usePoll('a', load, done));
    await advance(0);
    hook.unmount();
    expect(signal?.aborted).toBe(true);
  });
});
