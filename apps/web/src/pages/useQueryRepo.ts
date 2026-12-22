import { useSearchParams } from 'react-router';
import type { Schemas } from '../api/client';
import { useCurrentRepo, useSession } from '../session';

/** /setup and /audit name their repository in the query string; default to the first usable one. */
export function useQueryRepo(usable: (repo: Schemas['Repository']) => boolean) {
  const { session } = useSession();
  const [params, setParams] = useSearchParams();
  const requested = params.get('repo_id');
  const repoId = requested ?? (session.repositories.find(usable) ?? session.repositories[0])?.id ?? null;
  const repo = useCurrentRepo(repoId);
  return { repoId, repo, params, setParams };
}
