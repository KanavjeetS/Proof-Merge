import { useState } from 'react';
import { Link, useLocation, useParams } from 'react-router';
import { api, unwrap, type Schemas } from '../api/client';
import { PairedTrace } from '../components/Trace';
import { CopyButton, DataTable, Loading, PageHeading, ProblemNotice, VerdictMark } from '../components/ui';
import { number } from '../lib/format';
import { orderedTrace, sqlTrace, type Trace } from '../lib/trace';
import { useLoad } from '../lib/useLoad';
import { findingSentence, metricName, reasonText, withdrawn } from '../lib/words';
import { useCurrentRepo } from '../session';
import { runPath } from './Run';

type Detail = Schemas['FindingDetail'];

/** The key holds its own percent escapes, so decode the path segment exactly once. */
function findingKey(pathname: string): string {
  const segment = pathname.replace(/\/+$/, '').split('/').pop() ?? '';
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

export function FindingPage() {
  const runId = useParams().id!;
  const key = findingKey(useLocation().pathname);
  const load = useLoad(`${runId}|${key}`, async (signal) => {
    const [detail, run] = await Promise.all([
      unwrap(api.GET('/v1/runs/{run_id}/findings/{key}', { params: { path: { run_id: runId, key } }, signal })),
      unwrap(api.GET('/v1/runs/{run_id}', { params: { path: { run_id: runId } }, signal })),
    ]);
    return { detail, run };
  });
  useCurrentRepo(load.data?.run.repo_id);
  const title = load.data ? findingSentence(load.data.detail.finding) : 'Finding';

  return (
    <>
      <PageHeading title={title}>{title}</PageHeading>
      <p><Link to={runPath(runId)}>Back to the run</Link></p>
      {load.error ? <ProblemNotice error={load.error} onRetry={load.reload} /> : null}
      {!load.data && !load.error ? <Loading what="the finding" lines={8} /> : null}
      {load.data ? <Evidence detail={load.data.detail} run={load.data.run} /> : null}
    </>
  );
}

function Evidence({ detail, run }: { detail: Detail; run: Schemas['RunDetail'] }) {
  const { finding, attempts } = detail;
  const pairs = [...new Set([...(attempts?.base ?? []), ...(attempts?.head ?? [])].map((attempt) => attempt.pair))].sort();
  const [chosen, setChosen] = useState<number | null>(null);
  const divergence = finding.first_divergence ?? null;
  const pair = chosen ?? divergence?.pair ?? pairs[0] ?? 1;
  const base = attempts?.base.find((attempt) => attempt.pair === pair);
  const head = attempts?.head.find((attempt) => attempt.pair === pair);

  const stale = withdrawn(run);

  return (
    <>
      {stale ? (
        <p className="notice">
          <strong>This result no longer applies to pull request #{run.pull_number}.</strong>{' '}
          <Link to={runPath(run.id)}>Open the run</Link>
        </p>
      ) : null}
      {!stale && !run.current ? <p className="notice">A newer attempt of this comparison exists.</p> : null}
      <p className="status">
        <VerdictMark verdict={stale ? null : finding.decision} pending="Out of date" />
        <span>{metricName(finding.metric)}</span>
        <span>Request <code>{finding.case}</code></span>
        <span>Budget {finding.maximum} {finding.unit}, fails from +{finding.minimum_increase}</span>
        <span>{finding.breaches} of {finding.required_sample_size} pairs over budget</span>
        {finding.input_size != null ? <span>Input size {finding.input_size}</span> : null}
      </p>
      <p className="quiet">{reasonText(finding.reason)}.</p>
      {!stale && run.superseded_by_run_id ? <p className="notice">This run is superseded. <Link to={runPath(run.superseded_by_run_id)}>Open the newer run</Link></p> : null}

      <section aria-labelledby="trace">
        <h2 id="trace">Paired trace for request {finding.case}</h2>
        {detail.evidence_status === 'expired' ? (
          <p className="notice">The recorded statements expired with the run's retention period. The counts above remain. Replay the run to record them again.</p>
        ) : null}
        {detail.evidence_status === 'unavailable' ? (
          <p className="notice">The recorded statements are not available, so the lanes and per-statement attribution cannot be shown.</p>
        ) : null}
        {attempts ? (
          <>
            <fieldset className="pairs">
              <legend>Pair</legend>
              {pairs.map((value) => (
                <label key={value}>
                  <input type="radio" name="pair" checked={value === pair} onChange={() => setChosen(value)} /> {value}
                </label>
              ))}
            </fieldset>
            {base && head ? (
              <Traces run={run} finding={finding} base={base} head={head} />
            ) : (
              <p className="notice">Pair {pair} is missing {base ? 'its head' : 'its base'} attempt, so it cannot be compared.</p>
            )}
            <Attempts
              rows={[
                ...(base ? [{ arm: 'Base', attempt: base, counted: countedIn(run, finding.case, 'base', base) }] : []),
                ...(head ? [{ arm: 'Head', attempt: head, counted: countedIn(run, finding.case, 'head', head) }] : []),
              ]}
            />
          </>
        ) : null}
        <dl className="facts">
          <div>
            <dt>Measured per pair</dt>
            <dd>base {finding.base_samples?.map(number).join(', ') ?? 'missing'}; head {finding.head_samples?.map(number).join(', ') ?? 'missing'}</dd>
          </div>
          <div>
            <dt>Telemetry source</dt>
            <dd>{finding.source ? `${finding.source.source} ${finding.source.version}, ${finding.source.completeness}` : 'not recorded'}</dd>
          </div>
          <div>
            <dt>First difference</dt>
            <dd>
              {divergence ? (
                <>
                  <code>{divergence.operation}</code>: {String(divergence.base)} in base, {String(divergence.head)} in head
                  (pair {divergence.pair}{divergence.position ? `, position ${divergence.position}` : ''}
                  {divergence.reason ? `, ${divergence.reason}` : ''})
                </>
              ) : 'Not attributed: the evidence does not show which operation changed.'}
            </dd>
          </div>
          <div>
            <dt>Source location</dt>
            <dd>Not available. ProofMerge does not record the file or line that issued an operation.</dd>
          </div>
        </dl>
      </section>

      <Cause finding={finding} />
      <Replay detail={detail} />
    </>
  );
}

/**
 * Whether an arm's counts for this pair were recorded. An empty list also stands for "could not be counted",
 * so only the pair's sample shows that it means zero.
 */
function countedIn(run: Schemas['RunDetail'], request: string, arm: 'base' | 'head', attempt: Schemas['Attempt']) {
  const measured = (metric: string) => run.measurements.find((row) => row.case === request && row.metric === metric);
  const sampled = (metric: string) => measured(metric)?.[`${arm}_samples`]?.[attempt.pair - 1] != null;
  return {
    // A wrong response also leaves the sample empty, but the statements listed then were still counted.
    sql: attempt.sql.length > 0 || sampled('sql.select.count'),
    // A model list can be partial, so it counts only with a sample, or when the workload does not measure it.
    model: measured('inference.attempt.count') ? sampled('inference.attempt.count') : attempt.model.length > 0,
  };
}

function Traces(props: {
  run: Schemas['RunDetail'];
  finding: Detail['finding'];
  base: Schemas['Attempt'];
  head: Schemas['Attempt'];
}) {
  const { run, finding, base, head } = props;
  const counted = {
    base: countedIn(run, finding.case, 'base', base),
    head: countedIn(run, finding.case, 'head', head),
  };
  /** Say why there are no lanes, unless this kind of work was neither measured nor seen. */
  const absent = (kind: 'sql' | 'model', metric: string, title: string) => {
    const seen = base[kind].length || head[kind].length
      || run.measurements.some((row) => row.case === finding.case && row.metric === metric);
    if (!seen || (counted.base[kind] && counted.head[kind])) return null;
    const arms = counted.base[kind] ? 'head' : counted.head[kind] ? 'base' : 'either revision';
    return <p key={kind} className="notice">{title} were not recorded for {arms} in this pair, so no lanes are drawn.</p>;
  };
  const sql = counted.base.sql && counted.head.sql && (base.sql.length || head.sql.length)
    ? sqlTrace(base.sql, head.sql, finding.first_divergence?.fingerprint)
    : null;
  const model = counted.base.model && counted.head.model && (base.model.length || head.model.length)
    ? orderedTrace(base.model.map((call) => call.operation), head.model.map((call) => call.operation))
    : null;
  const sqlPanel = sql ? (
    <TracePanel
      key="sql"
      trace={sql}
      title="SQL reads"
      noun="reads"
      note="Statements both revisions ran come first, then what each ran beyond that. Execution order between queries is not recorded."
    />
  ) : absent('sql', 'sql.select.count', 'SQL reads');
  const modelPanel = model ? (
    <TracePanel key="model" trace={model} title="Model attempts" noun="attempts" note="In the order the attempts were made." />
  ) : absent('model', 'inference.attempt.count', 'Model attempts');
  const panels = finding.metric === 'inference.attempt.count' ? [modelPanel, sqlPanel] : [sqlPanel, modelPanel];
  if (!sqlPanel && !modelPanel) return <p>No statements or model attempts were recorded for this pair.</p>;
  return <>{panels}</>;
}

function TracePanel({ trace, title, noun, note }: { trace: Trace; title: string; noun: string; note: string }) {
  return (
    <div className="trace-panel">
      <h3>{title}</h3>
      <PairedTrace trace={trace} noun={noun} caption={title} />
      <p className="quiet">{note}</p>
      <DataTable
        caption={`${title} by operation`}
        captionHidden
        rows={trace.groups}
        rowKey={(group, index) => group.fingerprint ?? `${group.label}-${index}`}
        columns={[
          { header: 'Operation', cell: (group) => (
            <code title={group.fingerprint ? `Query fingerprint ${group.fingerprint}` : undefined}>
              {group.label}{group.fingerprint ? ` ${group.fingerprint.slice(0, 6)}` : ''}
            </code>
          ) },
          { header: 'Base', numeric: true, cell: (group) => group.base },
          { header: 'Head', numeric: true, cell: (group) => group.head },
          { header: 'Change', numeric: true, cell: (group) => group.head === group.base ? 'same' : group.head > group.base ? `+${group.head - group.base}` : group.head - group.base },
        ]}
      />
    </div>
  );
}

type Outcome = { arm: string; attempt: Schemas['Attempt']; counted: { sql: boolean; model: boolean } };

function Attempts({ rows }: { rows: Outcome[] }) {
  const calls = rows.flatMap(({ arm, attempt }) => attempt.model.map((call) => ({ arm, ...call })));
  return (
    <>
      <h3>Request outcome</h3>
      <DataTable
        caption="Request outcome in this pair"
        captionHidden
        rows={rows}
        rowKey={(row) => row.arm}
        columns={[
          { header: 'Revision', cell: (row) => row.arm },
          { header: 'HTTP status', numeric: true, cell: (row) => row.attempt.http_status ?? 'none' },
          { header: 'Response check', cell: ({ attempt }) => attempt.oracle === 'ok' ? 'matches expected' : attempt.oracle === 'missing' ? 'not recorded' : `wrong ${attempt.oracle}` },
          { header: 'SQL reads', numeric: true, cell: (row) => row.counted.sql ? row.attempt.sql.reduce((sum, item) => sum + item.calls, 0) : 'not recorded' },
          { header: 'Model attempts', numeric: true, cell: (row) => row.counted.model ? row.attempt.model.length : 'not recorded' },
          { header: 'Duration', numeric: true, cell: (row) => row.attempt.duration_ms == null ? 'not recorded' : `${row.attempt.duration_ms} ms` },
        ]}
      />
      {calls.length ? (
        <DataTable
          caption="Model attempts (simulated)"
          rows={calls}
          rowKey={(_row, index) => String(index)}
          columns={[
            { header: 'Revision', cell: (row) => row.arm },
            { header: 'Operation', cell: (row) => <code>{row.operation}</code> },
            { header: 'Number', numeric: true, cell: (row) => row.number },
            { header: 'Reason', cell: (row) => row.reason },
            { header: 'Outcome', cell: (row) => row.outcome.replace('_', ' ') },
            { header: 'Model', cell: (row) => row.model },
            { header: 'Charge', cell: (row) => row.billing },
          ]}
        />
      ) : null}
    </>
  );
}

const CAUSE = {
  hypothesis: 'The cause is a hypothesis. No control has shown that the changed operation produces this result.',
  supported: 'A registered change removed the violation and its no-op control kept it, so the cause is supported.',
  rejected: 'Every registered change was tried and rejected. The cause is not known.',
};

function Cause({ finding }: { finding: Detail['finding'] }) {
  const interventions = finding.interventions ?? [];
  return (
    <section aria-labelledby="cause">
      <h2 id="cause">Cause</h2>
      <p>{finding.cause_status ? CAUSE[finding.cause_status] : 'No cause is recorded.'}</p>
      <DataTable
        caption="Intervention matrix"
        rows={interventions}
        rowKey={(row) => row.key}
        empty={<p>No intervention was registered for this workload.</p>}
        columns={[
          { header: 'Change tried', cell: (row) => <><code>{row.key}</code> <span className="quiet">{row.kind}</span></> },
          { header: 'Result', cell: (row) => row.status === 'supported' ? 'Supports the cause' : row.status === 'rejected' ? 'Rejected' : 'Inconclusive' },
          { header: 'With change', numeric: true, cell: (row) => number(row.intervened) },
          { header: 'No-op control', numeric: true, cell: (row) => number(row.noop) },
          { header: 'Response check', cell: (row) => row.quality ?? 'not measured' },
          { header: 'Held-out requests', cell: (row) => row.held_out_cases.join(', ') || 'none' },
        ]}
      />
    </section>
  );
}

function Replay({ detail }: { detail: Detail }) {
  const { replay } = detail;
  return (
    <section aria-labelledby="replay">
      <h2 id="replay">Reproduce</h2>
      {replay.command ? (
        <>
          <pre tabIndex={0} aria-label="Replay command"><code>{replay.command}</code></pre>
          <CopyButton text={replay.command} label="Copy replay command" />
          <p className="quiet">Run it from a ProofMerge checkout. A reproduced regression exits with code 1.</p>
        </>
      ) : (
        <p>There is no local command for this workload. Use Replay this run on the run page to measure the same revisions again.</p>
      )}
      <dl className="facts">
        <div><dt>Request</dt><dd><code>{replay.case}</code></dd></div>
        <div><dt>Base</dt><dd><code>{replay.base}</code></dd></div>
        <div><dt>Head</dt><dd><code>{replay.head}</code></dd></div>
        <div><dt>Workload</dt><dd><code>{replay.workload_key}</code> version {replay.workload_version}</dd></div>
        <div><dt>Comparison digest</dt><dd><code>{replay.comparison_digest}</code></dd></div>
      </dl>
    </section>
  );
}
