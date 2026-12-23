import { Link, Navigate } from 'react-router';
import { DataTable, PageHeading } from '../components/ui';
import { useSession } from '../session';

export function HomePage() {
  const { repositories } = useSession().session;
  const target = (repo: (typeof repositories)[number]) =>
    `/repos/${encodeURIComponent(repo.id)}${repo.role === 'finance' ? '/cost' : ''}`;
  if (repositories.length === 1) return <Navigate to={target(repositories[0]!)} replace />;
  return (
    <>
      <PageHeading title="Repositories">Repositories</PageHeading>
      <DataTable
        caption="Repositories you can open"
        captionHidden
        rows={repositories}
        rowKey={(repo) => repo.id}
        empty={
          <p>
            No repositories yet. Install the ProofMerge GitHub App on a repository you can access, then sign out and
            sign in again.
          </p>
        }
        columns={[
          { header: 'Repository', cell: (repo) => <Link to={target(repo)}>{repo.full_name}</Link> },
          { header: 'Your role', cell: (repo) => repo.role },
        ]}
      />
    </>
  );
}
