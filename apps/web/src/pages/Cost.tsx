import { useState } from 'react';
import { useParams, useSearchParams } from 'react-router';
import { api, unwrap } from '../api/client';
import { DataTable, Loading, PageHeading, ProblemNotice } from '../components/ui';
import { formatDay, plural } from '../lib/format';
import { formatNano, formatUsd, project } from '../lib/money';
import { useLoad } from '../lib/useLoad';
import { useCurrentRepo } from '../session';

const WINDOWS = ['7', '30', '90'];

export function CostPage() {
  const repoId = useParams().id!;
  const repo = useCurrentRepo(repoId);
  const [params, setParams] = useSearchParams();
  const days = WINDOWS.includes(params.get('days') ?? '') ? params.get('days')! : '30';
  const [volume, setVolume] = useState('10000');
  const load = useLoad(`${repoId}|${days}`, (signal) =>
    unwrap(api.GET('/v1/repos/{repo_id}/cost', {
      params: { path: { repo_id: repoId }, query: { days: Number(days) } },
      signal,
    })));
  const cost = load.data;
  const projected = cost ? project(cost.cost_per_successful_task_nano_usd, volume) : null;
  const models = Object.entries(cost?.models ?? {});

  return (
    <>
      <PageHeading title={`Cost, ${repo?.full_name ?? 'repository'}`}>
        {!cost ? 'Simulated inference cost'
          : cost.cost_per_successful_task_nano_usd === null ? 'Cost per successful task is unknown'
            : `Simulated ${formatUsd(cost.cost_per_successful_task_nano_usd)} per successful task`}
      </PageHeading>
      <p>All figures are simulated from scripted model replies and a price snapshot. They are not spend or a bill.</p>
      <label className="inline">
        Window
        <select value={days} onChange={(event) => setParams({ days: event.target.value })}>
          {WINDOWS.map((value) => <option key={value} value={value}>Last {value} days</option>)}
        </select>
      </label>
      {load.error ? <ProblemNotice error={load.error} onRetry={load.reload} /> : null}
      {!cost && !load.error ? <Loading what="the cost report" lines={6} /> : null}
      {cost ? (
        <>
          <section aria-labelledby="measured">
            <h2 id="measured">Measured in completed runs</h2>
            {cost.attempts === 0 ? <p className="notice">No model attempts were recorded in this window, so there is no cost to total.</p> : null}
            {cost.attempts > 0 && cost.total_nano_usd === null ? (
              <p className="notice">Some usage or a price is unknown, so no total is shown. A partial sum would understate it.</p>
            ) : null}
            <dl className="facts">
              <div><dt>Window</dt><dd>{formatDay(cost.window_start)} to {formatDay(cost.window_end)}</dd></div>
              <div><dt>Runs</dt><dd>{plural(cost.runs_counted, 'completed run')} counted, {cost.runs_excluded} not complete and left out</dd></div>
              <div><dt>Simulated cost total</dt><dd>{formatUsd(cost.total_nano_usd)}</dd></div>
              <div><dt>Simulated cost per successful task</dt><dd>{formatUsd(cost.cost_per_successful_task_nano_usd)}</dd></div>
              <div><dt>Successful tasks</dt><dd>{cost.successful_tasks}</dd></div>
              <div>
                <dt>Attempts with known usage</dt>
                <dd>
                  {cost.attempts_with_usage} of {cost.attempts}
                  {cost.known_usage_fraction === null ? '' : ` (${Math.floor(cost.known_usage_fraction * 100)}%)`}
                </dd>
              </div>
              <div><dt>Priced as of</dt><dd>{cost.priced_as_of ?? 'unknown or mixed dates'}</dd></div>
            </dl>
            <DataTable
              caption="Model mix"
              rows={models}
              rowKey={(row) => row[0]}
              empty={<p>No models were called.</p>}
              columns={[
                { header: 'Model', cell: (row) => <code>{row[0]}</code> },
                { header: 'Attempts', numeric: true, cell: (row) => row[1] },
              ]}
            />
          </section>
          <section aria-labelledby="projection">
            <h2 id="projection">Projection at your volume</h2>
            <p>This is arithmetic on the measured cost per task, not a measurement.</p>
            <label className="inline">
              Successful tasks per month
              <input value={volume} inputMode="numeric" onChange={(event) => setVolume(event.target.value)} />
            </label>
            <p aria-live="polite">
              {cost.cost_per_successful_task_nano_usd === null
                ? 'No projection: the measured cost per task is unknown.'
                : projected === null
                  ? 'Enter a whole number of tasks.'
                  : <>Projected simulated cost per month: <strong>{formatNano(projected)}</strong></>}
            </p>
          </section>
        </>
      ) : null}
    </>
  );
}
