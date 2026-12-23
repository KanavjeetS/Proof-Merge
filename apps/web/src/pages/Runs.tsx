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
      <section className="overview" aria-label="Run overview">
        <div className="eyebrow">Comparison history</div>
        <PageHeading title={`Runs, ${repo?.full_name ?? 'repository'}`}>
        Runs{repo ? <> in <span className="nowrap">{repo.full_name}</span></> : null}
        </PageHeading>
        {runs.data && runs.data.items.length > 0 ? <Overview items={runs.data.items} /> : null}
        <svg className="flow" viewBox="0 0 390 164" fill="none" aria-hidden="true">
          {Array.from({ length: 11 }, (_, i) => (
            <path key={i} d={`M0 ${18 + i * 5} C142 ${18 + i * 5} 130 ${146 - i * 5} 270 82 H390`}
              stroke="#ad97ff" strokeOpacity=".6" />
          ))}
          <path d="M0 136 C144 136 134 82 270 82 H390" stroke="#5af5d5" strokeWidth="2" />
          <path className="pulse" d="M0 136 C144 136 134 82 270 82 H390" stroke="white" strokeWidth="3" />
          <circle cx="270" cy="82" r="23" fill="#60fede" fillOpacity=".14" />
          <circle cx="270" cy="82" r="10" fill="#201849" stroke="#60fede" strokeWidth="3" />
        </svg>
      </section>
      <div className="tools">
        <h2>Run history</h2>
        {filtered ? <button className="link" type="button" onClick={() => setParams({})}>Reset filters</button> : null}
        <Link className="button" to={`/setup?repo_id=${encodeURIComponent(repoId)}`}>Open setup →</Link>
      </div>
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

function Overview({ items }: { items: Schemas['RunSummary'][] }) {
  const current = items.filter((item) => item.current && item.state !== 'superseded');
  const failed = current.find((item) => item.verdict === 'fail');
  return (
    <div className="overview-body">
      <dl>
        {(['fail', 'pass', 'inconclusive'] as const).map((kind) => (
          <div key={kind} className={kind}>
            <dt>{{ fail: 'Failed', pass: 'Passed', inconclusive: 'Inconclusive' }[kind]}</dt>
            <dd>{current.filter((item) => item.verdict === kind).length}</dd>
          </div>
        ))}
      </dl>
      <span>Current verdicts on this page</span>
      {failed ? <Link to={`/runs/${encodeURIComponent(failed.id)}`}>Inspect latest failure →</Link> : null}
    </div>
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
