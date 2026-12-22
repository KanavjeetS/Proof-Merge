import { createContext, useContext, useEffect } from 'react';
import type { Schemas } from './api/client';

export interface SessionContext {
  session: Schemas['SessionView'];
  setRepoId: (id: string | null) => void;
}

export const Session = createContext<SessionContext | null>(null);

export function useSession(): SessionContext {
  const context = useContext(Session);
  if (!context) throw new Error('No session');
  return context;
}

/** Tell the top bar which repository the page belongs to. */
export function useCurrentRepo(repoId: string | null | undefined): Schemas['Repository'] | undefined {
  const { session, setRepoId } = useSession();
  useEffect(() => {
    if (repoId) setRepoId(repoId);
  }, [repoId, setRepoId]);
  return session.repositories.find((repo) => repo.id === repoId);
}

export const canMaintain = (repo: Schemas['Repository'] | undefined): boolean =>
  repo?.role === 'maintainer' || repo?.role === 'owner';

export function csrfHeaders(session: Schemas['SessionView']): Record<string, string> {
  return { 'X-CSRF-Token': session.csrf_token };
}
