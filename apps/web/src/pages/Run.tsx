import { useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router';
import { api, toApiError, unwrap, type Schemas } from '../api/client';
import { CompactTrace } from '../components/Trace';
import { DataTable, Loading, PageHeading, ProblemNotice, Sha, VerdictMark } from '../components/ui';
import { formatTime, number } from '../lib/format';
import { formatUsd } from '../lib/money';
import { useAction } from '../lib/useAction';
import { usePoll } from '../lib/usePoll';
import { ACTIVE, findingSentence, headline, leadFinding, metricName, reasonText, stateName, withdrawn } from '../lib/words';
import { canMaintain, csrfHeaders, useCurrentRepo, useSession } from '../session';

type Run = Schemas['RunDetail'];

/** Reading order only: what failed, then what is unknown, then the rest. */
const ORDER = { fail: 0, inconclusive: 1, pass: 2 };

export function runPath(id: string): string {
  return `/runs/${encodeURIComponent(id)}`;
}

export function findingPath(runId: string, key: string): string {
  return `${runPath(runId)}/findings/${encodeURIComponent(key)}`;
}

export function loadRun(runId: string) {
  return async (etag: string | null, signal: AbortSignal) => {
    const { data, error, response } = await api.GET('/v1/runs/{run_id}', {
      params: { path: { run_id: runId } },
      headers: etag ? { 'If-None-Match': etag } : {},
      signal,
    });
    if (response.status === 304) return { etag };
    if (!data) throw toApiError(error, response);
    return { data, etag: response.headers.get('etag') };
  };
}

export function RunPage() {
  const runId = useParams().id!;
  const poll = usePoll<Run>(runId, loadRun(runId), (run) => !ACTIVE.has(run.state));
  const run = poll.data;
  const repo = useCurrentRepo(run?.repo_id);
  const active = run ? ACTIVE.has(run.state) : false;

  // Announce a change of state or verdict, never a repeat of what is already on screen.
  const signature = run ? `${run.id}|${run.state}|${run.verdict}|${run.cancel_requested}|${run.current}` : '';
  const [announced, setAnnounced] = useState({ signature: '', text: '' });
  if (run && announced.signature !== signature) {
    const sameRun = announced.signature.startsWith(`${run.id}|`);
    setAnnounced({ signature, text: sameRun ? headline(run) : '' });
  }

  return (
    <>
      <PageHeading title={run ? headline(run) : 'Run'}>{run ? headline(run) : 'Run'}</PageHeading>
      <p className="visually-hidden" role="status" aria-live="polite" data-testid="announcer">{announced.text}</p>
      {poll.error ? (
        <>
          <ProblemNotice error={poll.error} onRetry={poll.refresh} />
          {run && poll.updatedAt ? (
            <p className="quiet">Showing what was last loaded at {new Date(poll.updatedAt).toLocaleTimeString()}. Retrying automatically.</p>
          ) : null}
        </>
      ) : null}
      {!run && !poll.error ? <Loading what="the run" lines={8} /> : null}
      {run ? <Report run={run} repo={repo} active={active} updatedAt={poll.updatedAt} refresh={poll.refresh} /> : null}
    </>
  );
}

function Report(props: {
  run: Run;
  repo: Schemas['Repository'] | undefined;
  active: boolean;
  updatedAt: number | null;
  refresh: () => void;
}) {
  const { run, repo, active } = props;
  const lead = leadFinding(run.findings);
  const expired = run.artifacts.some((artifact) => artifact.expired);
  const scale = Math.max(1, ...run.findings.flatMap((finding) => [finding.base ?? 0, finding.head ?? 0]));

  const stale = withdrawn(run);

  return (
    <>
      {stale ? <Withdrawn run={run} /> : null}
      {!run.current && !stale ? <p className="notice">A newer attempt of this comparison exists.</p> : null}
      <p className="status">
        <VerdictMark verdict={stale ? null : run.verdict} pending={stale ? 'Out of date' : stateName(run.state)} />
        <span>{stateName(run.state)}</span>
        {stale && run.verdict ? <span>Recorded verdict: {run.verdict}</span> : null}
        <span>{run.enforcement === 'enforced' ? 'Enforced check' : 'Advisory check'}</span>
        {run.decision ? (
          <span>
            {run.decision.check_conclusion ? `GitHub conclusion: ${run.decision.check_conclusion}, exit code` : 'Exit code'}{' '}
            {run.decision.exit_code}
          </span>
        ) : null}
        <span>{run.coverage ? `Coverage ${run.coverage.observed} of ${run.coverage.required} required checks` : 'Coverage not recorded'}</span>
      </p>
      {run.reason_code ? <p>{reasonText(run.reason_code)}.</p> : null}
      {!stale && (run.state === 'superseded' || run.superseded_by_run_id) ? (
        <p className="notice">
          This run is superseded and its result no longer applies to the pull request.{' '}
          {run.superseded_by_run_id ? <Link to={runPath(run.superseded_by_run_id)}>Open the newer run</Link> : 'The newer run is not recorded.'}
        </p>
      ) : null}
      {run.state === 'cancelled' ? <p className="notice">This run was cancelled before it produced a verdict. Replay it to measure again.</p> : null}
      {active && run.cancel_requested ? <p className="notice">Cancellation requested. Waiting for the runner to stop.</p> : null}
      {run.coverage && run.coverage.observed < run.coverage.required && !active ? (
        <p className="notice">Coverage is partial: unmeasured checks are not passes. See what is missing below.</p>
      ) : null}
      {expired ? <p className="notice">The recorded evidence has passed its retention period. Counts remain; per-statement detail is gone. Replay the run to record it again.</p> : null}

      <Actions run={run} repo={repo} active={active} refresh={props.refresh} />
      {active ? (
        <p className="quiet">
          Checking every 5 seconds.{props.updatedAt ? ` Last updated ${new Date(props.updatedAt).toLocaleTimeString()}.` : ''}
        </p>
      ) : null}

      {run.findings.length ? (
        <section aria-labelledby="findings">
          <h2 id="findings">Findings, largest change first</h2>
          {lead ? <p><Link to={findingPath(run.id, lead.key)}>Open the largest confirmed change and see where it first differs</Link></p> : null}
          <DataTable
            caption="Findings"
            captionHidden
            rows={run.findings}
            rowKey={(finding) => finding.key}
            columns={[
              { header: 'Finding', cell: (finding) => <Link to={findingPath(run.id, finding.key)}>{findingSentence(finding)}</Link> },
              { header: 'Base and head', cell: (finding) => (
                <div className="compact">
                  {finding.base === null || finding.head === null
                    ? <span className="quiet">missing</span>
                    : <CompactTrace base={finding.base} head={finding.head} max={scale} />}
                </div>
              ) },
              { header: 'Base', numeric: true, cell: (finding) => number(finding.base) },
              { header: 'Head', numeric: true, cell: (finding) => number(finding.head) },
              { header: 'Budget', numeric: true, cell: (finding) => `${finding.maximum} max` },
              { header: 'Cause', cell: (finding) => finding.cause_status ?? 'unknown' },
            ]}
          />
        </section>
      ) : null}

      <section aria-labelledby="baseline">
        <h2 id="baseline">Base compared with head</h2>
        <DataTable
          caption="Median of the paired runs for each required check"
          rows={[...run.measurements].sort((a, b) => ORDER[a.decision] - ORDER[b.decision])}
          rowKey={(row) => row.key}
          empty={<p>{active ? 'Measurements appear when the run finishes.' : 'No measurements were recorded.'}</p>}
          columns={[
            { header: 'Request', cell: (row) => <code>{row.case}</code> },
            { header: 'Metric', cell: (row) => metricName(row.metric) },
            { header: 'Base', numeric: true, cell: (row) => number(row.base) },
            { header: 'Head', numeric: true, cell: (row) => number(row.head) },
            { header: 'Change', numeric: true, cell: (row) => row.delta === null ? 'unknown' : row.delta > 0 ? `+${row.delta}` : row.delta },
            { header: 'Budget', numeric: true, cell: (row) => `${row.maximum} max, +${row.minimum_increase}` },
            { header: 'Pairs', numeric: true, cell: (row) => `${row.sample_size} of ${row.required_sample_size}` },
            { header: 'Result', cell: (row) => (
              <>
                <VerdictMark verdict={row.decision} />
                <span className="quiet block">{reasonText(row.reason)}</span>
              </>
            ) },
          ]}
        />
      </section>

      {run.missingness.length ? (
        <section aria-labelledby="missing">
          <h2 id="missing">What is missing</h2>
          <DataTable
            caption="Missing or untrusted evidence"
            captionHidden
            rows={run.missingness}
            rowKey={(_row, index) => String(index)}
            columns={[
              { header: 'Request', cell: (row) => row.case ? <code>{row.case}</code> : 'whole run' },
              { header: 'Metric', cell: (row) => row.metric ? metricName(row.metric) : 'all' },
              { header: 'Why', cell: (row) => (
                <>
                  {reasonText(row.reason)}
                  {row.detail ? <span className="quiet block">{row.detail}</span> : null}
                </>
              ) },
            ]}
          />
        </section>
      ) : null}

      <Identity run={run} />
      {run.usage ? <UsageSection usage={run.usage} /> : null}

      {run.artifacts.length ? (
        <section aria-labelledby="artifacts">
          <h2 id="artifacts">Evidence files</h2>
          <DataTable
            caption="Evidence files"
            captionHidden
            rows={run.artifacts}
            rowKey={(row) => row.key}
            columns={[
              { header: 'File', cell: (row) => row.expired ? <code>{row.key}</code> : (
                <a href={`/v1/runs/${encodeURIComponent(run.id)}/artifacts/${encodeURIComponent(row.key)}`} download>{row.key}</a>
              ) },
              { header: 'Size in bytes', numeric: true, cell: (row) => row.size },
              { header: 'Digest', cell: (row) => <code title={row.digest}>{row.digest.slice(0, 16)}</code> },
              { header: 'Kept until', cell: (row) => <>{formatTime(row.expires_at)}{row.expired ? ' (expired)' : ''}</> },
            ]}
          />
        </section>
      ) : null}
    </>
  );
}

function Withdrawn({ run }: { run: Run }) {
  return (
    <p className="notice">
      <strong>This result no longer applies to pull request #{run.pull_number}.</strong>{' '}
      A newer comparison or attempt replaced it, so it is not what the GitHub check shows.{' '}
      {run.superseded_by_run_id
        ? <Link to={runPath(run.superseded_by_run_id)}>Open the newer run</Link>
        : <Link to={`/repos/${encodeURIComponent(run.repo_id)}?pull=${run.pull_number}`}>See the runs for this pull request</Link>}
    </p>
  );
}

function Actions({ run, repo, active, refresh }: { run: Run; repo: Schemas['Repository'] | undefined; active: boolean; refresh: () => void }) {
  const { session } = useSession();
  const navigate = useNavigate();
  const params = (key: string) => ({
    params: { path: { run_id: run.id }, header: { 'Idempotency-Key': key } },
    headers: csrfHeaders(session),
  });
  const cancel = useAction(async (key) => {
    await unwrap(api.POST('/v1/runs/{run_id}/cancel', params(key)));
    refresh();
  });
  const replay = useAction(async (key) => {
    const accepted = await unwrap(api.POST('/v1/runs/{run_id}/replay', params(key)));
    void navigate(runPath(accepted.run_id));
  });
  if (!canMaintain(repo)) {
    return repo ? <p className="quiet">Cancelling and replaying need the maintainer role.</p> : null;
  }
  return (
    <div className="actions">
      {active ? (
        <button type="button" disabled={cancel.busy || run.cancel_requested} onClick={() => void cancel.start()}>Cancel run</button>
      ) : (
        <button type="button" disabled={replay.busy} onClick={() => void replay.start()}>Replay this run</button>
      )}
      {cancel.error ? <ProblemNotice error={cancel.error} onRetry={() => void cancel.start()} /> : null}
      {replay.error ? <ProblemNotice error={replay.error} onRetry={() => void replay.start()} /> : null}
    </div>
  );
}

function Identity({ run }: { run: Run }) {
  const rows: [string, React.ReactNode][] = [
    ['Pull request', run.pull_number ? `#${run.pull_number}` : 'none (manual comparison)'],
    ['Author', run.author ?? 'not recorded'],
    ['Base', <code key="b">{run.revisions.base}</code>],
    ['Head', <code key="h">{run.revisions.head}</code>],
    ['Merge target', run.revisions.target ? <code key="t">{run.revisions.target}</code> : 'none'],
    ['Comparison mode', run.revisions.mode.replace('_', ' ')],
    ['Workload', <span key="w"><code>{run.workload_key}</code> version {run.workload_version}</span>],
    ['Policy version', run.policy_version],
    ['Comparison digest', <code key="d">{run.comparison_digest}</code>],
    ['Attempt', run.parent_run_id
      ? <span key="a">{run.attempt}, replay of <Link to={runPath(run.parent_run_id)}>run <Sha value={run.parent_run_id} /></Link></span>
      : run.attempt],
    ['Created', formatTime(run.created_at)],
    ['Started', formatTime(run.started_at)],
    ['Finished', formatTime(run.finished_at)],
  ];
  return (
    <section aria-labelledby="identity">
      <h2 id="identity">What was compared</h2>
      <dl className="facts">
        {rows.map(([name, value]) => (
          <div key={name}>
            <dt>{name}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

function UsageSection({ usage }: { usage: Schemas['Usage'] }) {
  const rows: [string, (arm: Schemas['UsageSummary']) => React.ReactNode][] = [
    ['Provenance', (arm) => arm.provenance],
    ['Model attempts', (arm) => arm.attempts],
    ['Attempts with usage', (arm) => arm.attempts_with_usage],
    ['Successful tasks', (arm) => arm.successful_tasks],
    ['Simulated cost', (arm) => formatUsd(arm.total_nano_usd)],
    ['Simulated cost per successful task', (arm) => formatUsd(arm.per_success_nano_usd)],
    ['Priced as of', (arm) => arm.priced_as_of ?? 'unknown'],
  ];
  return (
    <section aria-labelledby="usage">
      <h2 id="usage">Model usage (simulated)</h2>
      <p className="quiet">These are scripted model calls priced from a rate snapshot. Nothing was billed.</p>
      <DataTable
        caption="Simulated model usage"
        captionHidden
        rows={rows}
        rowKey={(row) => row[0]}
        columns={[
          { header: 'Measure', cell: (row) => row[0] },
          { header: 'Base', numeric: true, cell: (row) => row[1](usage.base) },
          { header: 'Head', numeric: true, cell: (row) => row[1](usage.head) },
        ]}
      />
    </section>
  );
}
