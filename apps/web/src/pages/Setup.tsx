import { useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router';
import { api, unwrap, type Schemas } from '../api/client';
import { DataTable, Loading, PageHeading, ProblemNotice } from '../components/ui';
import { formatTime } from '../lib/format';
import { useAction } from '../lib/useAction';
import { useLoad } from '../lib/useLoad';
import { metricName } from '../lib/words';
import { canMaintain, csrfHeaders, useSession } from '../session';
import { runPath } from './Run';
import { useQueryRepo } from './useQueryRepo';

const CHECKS = [
  ['installation', 'GitHub App installation'],
  ['policy', 'Approved policy'],
  ['workload', 'Default workload'],
  ['runner', 'Runner heartbeat'],
] as const;

export function SetupPage() {
  const { repoId, repo } = useQueryRepo((item) => item.role !== 'finance');
  const load = useLoad(repoId ?? '', async (signal) => {
    if (!repoId) return null;
    const path = { params: { path: { repo_id: repoId } }, signal };
    const [setup, workloads] = await Promise.all([
      unwrap(api.GET('/v1/repos/{repo_id}/setup', path)),
      unwrap(api.GET('/v1/repos/{repo_id}/workloads', path)),
    ]);
    return { setup, workloads };
  });
  const missing = CHECKS.filter(([name]) => !load.data?.setup[name].ok);
  const ready = load.data ? missing.length === 0 : null;
  const next = missing[0];

  return (
    <>
      <PageHeading title="Setup">
        {ready === null ? 'Setup' : ready ? 'Ready to compare revisions' : 'Setup is incomplete'}
      </PageHeading>
      {!repoId ? <p>No repositories yet. Install the ProofMerge GitHub App on a repository, then sign in again.</p> : null}
      {load.error ? <ProblemNotice error={load.error} onRetry={load.reload} /> : null}
      {repoId && !load.data && !load.error ? <Loading what="setup" lines={6} /> : null}
      {repoId && load.data ? (
        <>
          <div className="readiness">
            <strong>{CHECKS.length - missing.length} of {CHECKS.length} checks ready</strong>
            <progress aria-label="Setup progress" max={CHECKS.length} value={CHECKS.length - missing.length} />
            {next ? <span>Next step — {load.data.setup[next[0]].remedy ?? next[1]}</span>
              : canMaintain(repo) ? <a href="#compare">Go to comparison</a> : null}
          </div>
          <p>
            Checks for <strong>{repo?.full_name ?? repoId}</strong>. Choose another repository in the top bar. Installations and
            runners are registered by the server operator and cannot be chosen here.
          </p>
          <DataTable
            caption="Configuration checks"
            captionHidden
            rows={[...CHECKS]}
            rowKey={(row) => row[0]}
            columns={[
              { header: 'Check', cell: (row) => row[1] },
              { header: 'Status', cell: (row) => load.data!.setup[row[0]].ok ? 'Ready' : <strong>Needs action</strong> },
              { header: 'What to do', cell: (row) => load.data!.setup[row[0]].remedy ?? 'Nothing' },
            ]}
          />
          <p><button type="button" onClick={load.reload}>Check again</button></p>

          <h2>Runners</h2>
          <DataTable
            caption="Runners"
            captionHidden
            rows={load.data.setup.runners}
            rowKey={(row) => row.name}
            empty={<p>No runner is registered. Ask the server operator to create one and start it.</p>}
            columns={[
              { header: 'Runner', cell: (row) => <code>{row.name}</code> },
              { header: 'Last heartbeat', cell: (row) => row.last_seen_at ? formatTime(row.last_seen_at) : 'never' },
              { header: 'Status', cell: (row) => row.ok ? 'Responding' : 'Not responding' },
            ]}
          />

          <h2>Workloads</h2>
          <DataTable
            caption="Registered workloads"
            captionHidden
            rows={load.data.workloads.items}
            rowKey={(row) => row.id}
            empty={<p>No workload is registered. Register one with the admin command before running a comparison.</p>}
            columns={[
              { header: 'Workload', cell: (row) => <><code>{row.key}</code> version {row.version}{row.is_default ? ' (default)' : ''}</> },
              { header: 'Kind', cell: (row) => row.kind ?? 'not recorded' },
              { header: 'Requests', cell: (row) => row.cases.map((item) => (
                <span className="block" key={item.key}><code>{item.key}</code> <span className="quiet">{item.metrics.map(metricName).join(', ')}</span></span>
              )) },
            ]}
          />

          {canMaintain(repo) ? <Compare repoId={repoId} workloads={load.data.workloads.items} /> : null}
        </>
      ) : null}
    </>
  );
}

function Compare({ repoId, workloads }: { repoId: string; workloads: Schemas['Workload'][] }) {
  const { session } = useSession();
  const navigate = useNavigate();
  const [base, setBase] = useState('');
  const [head, setHead] = useState('');
  const [workload, setWorkload] = useState('');
  const create = useAction(async (key) => {
    const accepted = await unwrap(api.POST('/v1/repos/{repo_id}/runs', {
      params: { path: { repo_id: repoId }, header: { 'Idempotency-Key': key } },
      headers: csrfHeaders(session),
      body: { base: base.trim(), head: head.trim(), mode: 'explicit', workload_id: workload || null },
    }));
    void navigate(runPath(accepted.run_id));
  });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    void create.start();
  };
  const commit = '([0-9a-f]{40}|[0-9a-f]{64})';
  return (
    <section aria-labelledby="compare">
      <h2 id="compare">Run a comparison</h2>
      <p>There is no built-in sample run. To check the setup, compare two commits of this repository.</p>
      <form className="stack" onSubmit={submit}>
        <label>Base commit (full SHA)<input required value={base} pattern={commit} spellCheck={false} onChange={(event) => setBase(event.target.value)} /></label>
        <label>Head commit (full SHA)<input required value={head} pattern={commit} spellCheck={false} onChange={(event) => setHead(event.target.value)} /></label>
        <label>
          Workload
          <select value={workload} onChange={(event) => setWorkload(event.target.value)}>
            <option value="">Default workload</option>
            {workloads.map((item) => <option key={item.id} value={item.id}>{item.key} version {item.version}</option>)}
          </select>
        </label>
        <button type="submit" disabled={create.busy}>Run comparison</button>
      </form>
      {create.error ? <ProblemNotice error={create.error} onRetry={() => void create.start()} /> : null}
    </section>
  );
}
