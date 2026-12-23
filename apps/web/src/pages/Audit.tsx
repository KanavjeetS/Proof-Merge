import { api, unwrap } from '../api/client';
import { DataTable, Loading, PageHeading, ProblemNotice } from '../components/ui';
import { formatTime } from '../lib/format';
import { useLoad } from '../lib/useLoad';
import { useSession } from '../session';
import { useQueryRepo } from './useQueryRepo';

export function AuditPage() {
  const { session } = useSession();
  const { repoId, repo, params, setParams } = useQueryRepo((item) => item.role === 'owner');
  const cursor = params.get('cursor');
  const owner = repo?.role === 'owner';
  const load = useLoad(`${repoId}|${cursor}`, async (signal) => {
    if (!repoId) return null;
    return unwrap(api.GET('/v1/audit', { params: { query: { repo_id: repoId, ...(cursor ? { cursor } : {}) } }, signal }));
  });
  const page = (next: string | null) => setParams({ repo_id: repoId!, ...(next ? { cursor: next } : {}) });

  return (
    <>
      <PageHeading title={`Audit, ${repo?.full_name ?? 'repository'}`}>Audit log</PageHeading>
      <p>Read only. Events are kept for 180 days and contain no prompt or request content.</p>
      {!repoId ? <p>No repositories yet.</p> : null}
      {repo && !owner ? <p className="notice">The audit log is for repository owners. Your role here is {repo.role}.</p> : null}
      {load.error ? <ProblemNotice error={load.error} onRetry={load.reload} /> : null}
      {repoId && !load.data && !load.error ? <Loading what="the audit log" lines={6} /> : null}
      {load.data ? (
        <>
          <DataTable
            caption={`Events in ${repo?.full_name ?? 'this repository'}, newest first`}
            rows={load.data.items}
            rowKey={(row) => row.id}
            empty={<p>No events yet. Approving a policy or starting a run records one.</p>}
            columns={[
              { header: 'Time', cell: (row) => formatTime(row.created_at) },
              { header: 'Actor', cell: (row) => row.actor_kind === 'system' ? 'System'
                : row.actor_github_user_id === session.user.id ? `${session.user.login} (you)`
                  : `GitHub user ${row.actor_github_user_id ?? 'unknown'}` },
              { header: 'Action', cell: (row) => <code>{row.action}</code> },
              { header: 'Resource', cell: (row) => <code>{row.resource_id}</code> },
              { header: 'Reason', cell: (row) => <code>{row.reason_code}</code> },
            ]}
          />
          <nav className="pager" aria-label="Pages">
            {cursor ? <button type="button" onClick={() => page(null)}>First page</button> : null}
            {load.data.next_cursor ? <button type="button" onClick={() => page(load.data!.next_cursor)}>Next page</button> : null}
          </nav>
        </>
      ) : null}
    </>
  );
}
