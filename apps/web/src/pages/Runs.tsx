import { useState, type FormEvent } from 'react';
import { Link, useParams, useSearchParams } from 'react-router';
import { api, toApiError, type Schemas } from '../api/client';
import { DataTable, Loading, PageHeading, ProblemNotice, Sha, VerdictMark } from '../components/ui';
import { formatTime, plural } from '../lib/format';
import { usePoll } from '../lib/usePoll';
import { ACTIVE, reasonText, stateName, withdrawn } from '../lib/words';
import { useCurrentRepo } from '../session';

const FILTERS = ['verdict', 'state', 'enforcement', 'author', 'pull'] as const;

export function RunsPage() {
  const repoId = useParams().id!;
  const repo = useCurrentRepo(repoId);
  const [params, setParams] = useSearchParams();
  const query = Object.fromEntries(
    [...FILTERS, 'cursor'].map((name) => [name, params.get(name)]).filter(([, value]) => value),
  ) as Record<string, string>;
  const key = `${repoId}?${new URLSearchParams(query)}`;
  const runs = usePoll<Schemas['RunPage']>(
    key,
    async (_etag, signal) => {
      const { data, error, response } = await api.GET('/v1/repos/{repo_id}/runs', {
        params: { path: { repo_id: repoId }, query: query as never },
        signal,
      });
      if (!data) throw toApiError(error, response);
      return { data, etag: null };
    },
    (page) => !page.items.some((run) => ACTIVE.has(run.state)),
  );
  const filtered = FILTERS.some((name) => query[name]);

  return (
    <>
      <PageHeading title={`Runs, ${repo?.full_name ?? 'repository'}`}>
        Runs{repo ? <> in <span className="nowrap">{repo.full_name}</span></> : null}
      </PageHeading>
      <Filters key={params.toString()} values={query} onApply={(next) => setParams(next)} />
      {runs.error ? <ProblemNotice error={runs.error} onRetry={runs.refresh} /> : null}
      {runs.error?.code === 'insufficient_role' ? (
        <p><Link to={`/repos/${encodeURIComponent(repoId)}/cost`}>Open the cost report</Link></p>
      ) : null}
      {!runs.data && !runs.error ? <Loading what="runs" lines={6} /> : null}
      {runs.data ? (
        <>
          <DataTable
            caption="Comparisons, newest first"
            captionHidden
            rows={runs.data.items}
            rowKey={(run) => run.id}
            empty={
              filtered || query['cursor'] ? (
                <p>No runs match. <button type="button" className="link" onClick={() => setParams({})}>Clear the filters</button></p>
              ) : (
                <div>
                  <p>No comparisons yet.</p>
                  <p>
                    Open a pull request that changes a Python API, or{' '}
                    <Link to={`/setup?repo_id=${encodeURIComponent(repoId)}`}>check setup and start a comparison</Link>.
                  </p>
                </div>
              )
            }
            columns={[
              { header: 'Verdict', cell: (run) => <VerdictCell run={run} /> },
              { header: 'Pull request', cell: (run) => (
                <>
                  <span>{run.pull_number ? `#${run.pull_number}` : 'Manual'}</span>
                  <span className="quiet"> {run.author ?? 'author not recorded'}</span>
                </>
              ) },
              { header: 'Base to head', cell: (run) => <span className="nowrap"><Sha value={run.base_sha} /> to <Sha value={run.head_sha} /></span> },
              { header: 'State', cell: (run) => (
                <>
                  <span>{stateName(run.state)}{run.attempt > 1 ? `, attempt ${run.attempt}` : ''}</span>
                  {run.reason_code ? <span className="quiet block">{reasonText(run.reason_code)}</span> : null}
                </>
              ) },
              { header: 'Coverage', numeric: true, cell: (run) => run.coverage ? `${run.coverage.observed} of ${run.coverage.required}` : 'none' },
              { header: 'Findings', numeric: true, cell: (run) => run.finding_count },
              { header: 'Mode', cell: (run) => run.enforcement },
              { header: 'Created', cell: (run) => formatTime(run.created_at) },
            ]}
          />
          <nav className="pager" aria-label="Pages">
            <span className="quiet">{plural(runs.data.items.length, 'run')} on this page. Cost is not recorded per run.</span>
            {query['cursor'] ? (
              <button type="button" onClick={() => setParams(({ ...query, cursor: '' }))}>First page</button>
            ) : null}
            {runs.data.next_cursor ? (
              <button type="button" onClick={() => setParams({ ...query, cursor: runs.data!.next_cursor! })}>Next page</button>
            ) : null}
            <button type="button" onClick={runs.refresh}>Refresh</button>
          </nav>
        </>
      ) : null}
    </>
  );
}

function VerdictCell({ run }: { run: Schemas['RunSummary'] }) {
  const stale = withdrawn(run);
  return (
    <>
      <Link to={`/runs/${encodeURIComponent(run.id)}`} className="row-link">
        <VerdictMark verdict={stale ? null : run.verdict} pending={stale ? 'Out of date' : stateName(run.state)} />
        <span className="visually-hidden">, open run {run.pull_number ? `for pull request ${run.pull_number}` : run.head_sha.slice(0, 8)}</span>
      </Link>
      {stale ? (
        <span className="quiet block">
          No longer applies to the pull request.{run.verdict ? ` Recorded verdict: ${run.verdict}.` : ''}
        </span>
      ) : null}
      {!stale && !run.current ? <span className="quiet block">A newer attempt exists.</span> : null}
    </>
  );
}

function Filters({ values, onApply }: { values: Record<string, string>; onApply: (next: Record<string, string>) => void }) {
  const [draft, setDraft] = useState(values);
  const set = (name: string, value: string) => setDraft((previous) => ({ ...previous, [name]: value }));
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onApply(Object.fromEntries(FILTERS.map((name) => [name, draft[name] ?? '']).filter(([, value]) => value)));
  };
  const select = (name: string, label: string, options: string[]) => (
    <label>
      {label}
      <select value={draft[name] ?? ''} onChange={(event) => set(name, event.target.value)}>
        <option value="">Any</option>
        {options.map((option) => <option key={option} value={option}>{option}</option>)}
      </select>
    </label>
  );
  return (
    <form className="filters" onSubmit={submit} aria-label="Filter runs">
      {select('verdict', 'Verdict', ['pass', 'fail', 'inconclusive'])}
      {select('enforcement', 'Mode', ['advisory', 'enforced'])}
      {select('state', 'State', ['queued', 'leased', 'running', 'analyzing', 'complete', 'failed', 'cancelled', 'superseded'])}
      <label>
        Author
        <input value={draft['author'] ?? ''} maxLength={100} pattern="[A-Za-z0-9][A-Za-z0-9_\[\]\-]*" onChange={(event) => set('author', event.target.value)} />
      </label>
      <label>
        Pull request
        <input value={draft['pull'] ?? ''} inputMode="numeric" pattern="[1-9][0-9]{0,17}" onChange={(event) => set('pull', event.target.value)} />
      </label>
      <button type="submit">Apply filters</button>
    </form>
  );
}
