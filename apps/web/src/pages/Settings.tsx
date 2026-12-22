import { useState, type FormEvent } from 'react';
import { useParams, useSearchParams } from 'react-router';
import { api, ApiError, unwrap, type Schemas } from '../api/client';
import { DataTable, Loading, PageHeading, ProblemNotice } from '../components/ui';
import { formatTime } from '../lib/format';
import { formatUsd } from '../lib/money';
import { diff, draftFrom, invalidFields, toUpdate, type Change, type Draft } from '../lib/policy';
import { useAction } from '../lib/useAction';
import { useLoad } from '../lib/useLoad';
import { metricName } from '../lib/words';
import { csrfHeaders, useCurrentRepo, useSession } from '../session';

type Policy = Schemas['Policy'];

export function SettingsPage() {
  const repoId = useParams().id!;
  const repo = useCurrentRepo(repoId);
  const owner = repo?.role === 'owner';
  return (
    <>
      <PageHeading title={`Settings, ${repo?.full_name ?? 'repository'}`}>Budget policy</PageHeading>
      {!owner ? (
        <p className="notice">
          {repo ? `Settings are for repository owners. Your role here is ${repo.role}.` : 'Repository not found, or you have no access.'}
        </p>
      ) : (
        <>
          <Editor repoId={repoId} />
          <Runners repoId={repoId} />
          <Versions repoId={repoId} />
        </>
      )}
    </>
  );
}

async function fetchPolicy(repoId: string, signal?: AbortSignal): Promise<Policy | null> {
  try {
    return await unwrap(api.GET('/v1/repos/{repo_id}/policy', {
      params: { path: { repo_id: repoId } },
      ...(signal ? { signal } : {}),
    }));
  } catch (error) {
    if (error instanceof ApiError && error.code === 'policy_not_found') return null;
    throw error;
  }
}

function Editor({ repoId }: { repoId: string }) {
  const load = useLoad(repoId, async (signal) => ({ policy: await fetchPolicy(repoId, signal) }));
  if (load.error) return <ProblemNotice error={load.error} onRetry={load.reload} />;
  if (!load.data) return <Loading what="the policy" lines={8} />;
  return <Form repoId={repoId} initial={load.data.policy} />;
}

const isStale = (error: ApiError): boolean => error.status === 412 || error.code === 'policy_version_stale';

function Form({ repoId, initial }: { repoId: string; initial: Policy | null }) {
  const { session } = useSession();
  /** The version the draft was edited from; saving sends it as If-Match. */
  const [base, setBase] = useState(initial);
  const [draft, setDraft] = useState(() => draftFrom(initial));
  const [reason, setReason] = useState('budget_change');
  const [preview, setPreview] = useState(false);
  const [latest, setLatest] = useState<Policy | null>(null);
  const [saved, setSaved] = useState('');
  const changes = diff(draftFrom(base), draft);
  const invalid = invalidFields(draft);
  const creating = base === null;

  const save = useAction(async (key) => {
    try {
      const policy = await unwrap(api.PUT('/v1/repos/{repo_id}/policy', {
        params: { path: { repo_id: repoId }, header: { 'If-Match': `"${base?.version ?? 0}"` } },
        headers: { ...csrfHeaders(session), 'Idempotency-Key': key },
        body: toUpdate(draft, reason),
      }));
      setBase(policy);
      setDraft(draftFrom(policy));
      setPreview(false);
      setLatest(null);
      setSaved(`Saved as version ${policy.version}.`);
    } catch (error) {
      if (error instanceof ApiError && isStale(error)) {
        setLatest(await fetchPolicy(repoId));
        setPreview(false);
      }
      throw error;
    }
  });

  const edit = (next: Draft) => {
    setDraft(next);
    setPreview(false);
    setSaved('');
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setPreview(true);
  };
  const limit = (metric: string, field: 'maximum' | 'minimum_increase', value: string) =>
    edit({ ...draft, budgets: { ...draft.budgets, [metric]: { ...draft.budgets[metric]!, [field]: value } } });

  return (
    <section aria-labelledby="edit">
      <h2 id="edit">{creating ? 'Approve the first policy' : `Edit version ${base.version}`}</h2>
      {creating ? <p>No policy has been approved yet. These are the defaults; runs cannot start until you save.</p> : (
        <p className="quiet">Approved {formatTime(base.created_at)} by GitHub user {base.created_by}.</p>
      )}
      {latest ? <Conflict latest={latest} draft={draft}
        onKeep={() => { setBase(latest); setLatest(null); setPreview(true); }}
        onDiscard={() => { setBase(latest); setDraft(draftFrom(latest)); setLatest(null); }} /> : null}
      <form onSubmit={submit} noValidate>
        {Object.entries(draft.budgets).map(([metric, values]) => (
          <fieldset key={metric} className="budget">
            <legend>{metricName(metric)} per request</legend>
            <label>Maximum<input inputMode="numeric" value={values.maximum} onChange={(event) => limit(metric, 'maximum', event.target.value)} /></label>
            <label>Minimum increase to fail<input inputMode="numeric" value={values.minimum_increase} onChange={(event) => limit(metric, 'minimum_increase', event.target.value)} /></label>
          </fieldset>
        ))}
        <fieldset className="budget">
          <legend>Enforcement and retention</legend>
          <label>
            Enforcement
            <select value={draft.enforcement} onChange={(event) => edit({ ...draft, enforcement: event.target.value as Draft['enforcement'] })}>
              <option value="advisory">advisory (never blocks)</option>
              <option value="enforced">enforced (failures block)</option>
            </select>
          </label>
          <label>Evidence retention in days<input inputMode="numeric" value={draft.retentionDays} onChange={(event) => edit({ ...draft, retentionDays: event.target.value })} /></label>
        </fieldset>
        <p>Paid test budget: {formatUsd(String(base?.live_cap_nano_usd ?? 0))} per run. Live model calls are not available, so this stays at zero.</p>
        {invalid.length ? <p className="notice" role="alert">Fix these values: {invalid.join(', ')}. Use whole numbers.</p> : null}
        <button type="submit" disabled={invalid.length > 0 || (!creating && changes.length === 0)}>Preview changes</button>
        {!creating && changes.length === 0 ? <span className="quiet"> No changes to save.</span> : null}
      </form>

      {preview && !invalid.length ? (
        <div className="preview">
          <h3>Changes to save</h3>
          {creating ? <p>This creates version 1 with the values above.</p> : <Changes caption="Changes to save" changes={changes} from={`Version ${base.version}`} to="Your draft" />}
          <label>
            Reason code (lowercase, for the audit log)
            <input value={reason} pattern="[a-z][a-z0-9_]{0,63}" onChange={(event) => setReason(event.target.value)} />
          </label>
          <button type="button" disabled={save.busy || !/^[a-z][a-z0-9_]{0,63}$/.test(reason)} onClick={() => void save.start()}>
            Save new policy version
          </button>
        </div>
      ) : null}
      {save.error ? <ProblemNotice error={save.error} onRetry={() => void save.start()} /> : null}
      <p role="status">{saved}</p>
    </section>
  );
}

function Changes({ changes, caption, from, to }: { changes: Change[]; caption: string; from: string; to: string }) {
  return (
    <DataTable
      caption={caption}
      captionHidden
      rows={changes}
      rowKey={(row) => row.field}
      empty={<p>No differences.</p>}
      columns={[
        { header: 'Setting', cell: (row) => row.field },
        { header: from, numeric: true, cell: (row) => row.from },
        { header: to, numeric: true, cell: (row) => row.to },
      ]}
    />
  );
}

function Conflict({ latest, draft, onKeep, onDiscard }: { latest: Policy; draft: Draft; onKeep: () => void; onDiscard: () => void }) {
  return (
    <div className="notice conflict" role="region" aria-label="Conflicting policy version">
      <h3>Version {latest.version} was saved while you were editing</h3>
      <p>Your draft is unchanged below. These settings differ between the latest version and your draft.</p>
      <Changes caption="Latest version compared with your draft" changes={diff(draftFrom(latest), draft)} from={`Latest, version ${latest.version}`} to="Your draft" />
      <button type="button" onClick={onKeep}>Review my draft against version {latest.version}</button>
      <button type="button" onClick={onDiscard}>Discard my draft</button>
    </div>
  );
}

function Runners({ repoId }: { repoId: string }) {
  const load = useLoad(repoId, (signal) =>
    unwrap(api.GET('/v1/repos/{repo_id}/setup', { params: { path: { repo_id: repoId } }, signal })));
  return (
    <section aria-labelledby="runners">
      <h2 id="runners">Runner status</h2>
      {load.error ? <ProblemNotice error={load.error} onRetry={load.reload} /> : null}
      {!load.data && !load.error ? <Loading what="runners" lines={2} /> : null}
      {load.data ? (
        <DataTable
          caption="Runner status"
          captionHidden
          rows={load.data.runners}
          rowKey={(row) => row.name}
          empty={<p>No runner is registered.</p>}
          columns={[
            { header: 'Runner', cell: (row) => <code>{row.name}</code> },
            { header: 'Last heartbeat', cell: (row) => row.last_seen_at ? formatTime(row.last_seen_at) : 'never' },
            { header: 'Status', cell: (row) => row.ok ? 'Responding' : 'Not responding' },
          ]}
        />
      ) : null}
    </section>
  );
}

function Versions({ repoId }: { repoId: string }) {
  const [params, setParams] = useSearchParams();
  const cursor = params.get('cursor');
  const load = useLoad(`${repoId}|${cursor}`, (signal) =>
    unwrap(api.GET('/v1/repos/{repo_id}/policy/versions', {
      params: { path: { repo_id: repoId }, query: cursor ? { cursor } : {} },
      signal,
    })));
  return (
    <section aria-labelledby="versions">
      <h2 id="versions">Version history</h2>
      <p><button type="button" onClick={load.reload}>Reload history</button></p>
      {load.error ? <ProblemNotice error={load.error} onRetry={load.reload} /> : null}
      {load.data ? (
        <>
          <DataTable
            caption="Policy versions, newest first"
            captionHidden
            rows={load.data.items}
            rowKey={(row) => String(row.version)}
            empty={<p>No versions yet.</p>}
            columns={[
              { header: 'Version', cell: (row) => row.version },
              { header: 'Approved', cell: (row) => formatTime(row.created_at) },
              { header: 'By GitHub user', cell: (row) => row.created_by },
              { header: 'Enforcement', cell: (row) => row.enforcement },
              { header: 'Retention days', numeric: true, cell: (row) => row.artifact_retention_days },
              { header: 'Digest', cell: (row) => <code title={row.digest}>{row.digest.slice(0, 16)}</code> },
            ]}
          />
          <nav className="pager" aria-label="Version pages">
            {cursor ? <button type="button" onClick={() => setParams({})}>First page</button> : null}
            {load.data.next_cursor ? <button type="button" onClick={() => setParams({ cursor: load.data!.next_cursor! })}>Next page</button> : null}
          </nav>
        </>
      ) : null}
    </section>
  );
}
