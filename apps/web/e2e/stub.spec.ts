import { expect, type Page, type Route } from '@playwright/test';
import * as data from './fixtures';
import { audit, json, problem, test } from './harness';

const SHOTS = process.env['PROOFMERGE_SHOTS'];
const { REPO, RUN, NEWER, KEY } = data;
const RUN_PATH = `/runs/${RUN}`;
const FINDING_PATH = `${RUN_PATH}/findings/${encodeURIComponent(KEY)}`;

type Handler = (route: Route) => unknown;

/** Stub the whole API; `overrides` are keyed by "METHOD /path". */
async function stub(page: Page, overrides: Record<string, Handler> = {}) {
  const defaults: Record<string, Handler> = {
    'GET /v1/session': (route) => json(route, data.session()),
    [`GET /v1/repos/${REPO}/runs`]: (route) => json(route, data.runs),
    [`GET /v1/runs/${RUN}`]: (route) => json(route, data.run(), 200, { ETag: '"one"' }),
    [`GET /v1/runs/${RUN}/findings/${encodeURIComponent(KEY)}`]: (route) => json(route, data.finding()),
    [`GET /v1/repos/${REPO}/setup`]: (route) => json(route, data.setup),
    [`GET /v1/repos/${REPO}/workloads`]: (route) => json(route, data.workloads),
    [`GET /v1/repos/${REPO}/cost`]: (route) => json(route, data.cost),
    [`GET /v1/repos/${REPO}/policy`]: (route) => json(route, data.policy(), 200, { ETag: '"2"' }),
    [`GET /v1/repos/${REPO}/policy/versions`]: (route) => json(route, { items: [data.policy(2), data.policy(1, 5)], next_cursor: null }),
    'GET /v1/audit': (route) => json(route, data.audit),
  };
  const handlers = { ...defaults, ...overrides };
  await page.route('**/v1/**', (route) => {
    const request = route.request();
    const key = `${request.method()} ${new URL(request.url()).pathname}`;
    const handler = handlers[key];
    return handler ? handler(route) : problem(route, 404, 'not_stubbed', { detail: key });
  });
}

const ROUTES: [name: string, path: string, heading: RegExp, ready: string][] = [
  ['runs', `/repos/${REPO}`, /^Runs in/, 'table'],
  ['run', RUN_PATH, /Head runs 21 reads where base runs 1 on orders-20/, '#baseline'],
  ['finding', FINDING_PATH, /Head runs 21 reads/, '.trace'],
  ['setup', `/setup?repo_id=${REPO}`, /Setup is incomplete/, '#compare'],
  ['cost', `/repos/${REPO}/cost`, /Simulated \$0\.0015 per successful task/, '#projection'],
  ['settings', `/repos/${REPO}/settings`, /Budget policy/, '#versions'],
  ['audit', `/audit?repo_id=${REPO}`, /Audit log/, 'tbody tr'],
];

for (const scheme of ['light', 'dark'] as const) {
  test(`every route is accessible and fits, ${scheme}`, async ({ page }, info) => {
    test.setTimeout(120_000);
    await page.emulateMedia({ colorScheme: scheme, reducedMotion: 'reduce' });
    await stub(page);
    for (const [name, path, heading, ready] of ROUTES) {
      await page.goto(path);
      await expect(page.getByRole('heading', { level: 1 })).toHaveText(heading);
      await expect(page.locator(ready).first()).toBeVisible();
      await expect(page.locator('.loading')).toHaveCount(0);
      await expect(page).toHaveTitle(/ - ProofMerge$/);
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}-${info.project.name}-${scheme}.png`, fullPage: true });
      await audit(page, `${name} ${scheme}`);
    }
  });
}

test('keyboard: skip link, open the finding, focus lands on the heading', async ({ page }) => {
  await stub(page);
  await page.goto(RUN_PATH);
  await expect(page.locator('#baseline')).toBeVisible();
  await page.keyboard.press('Tab');
  await expect(page.getByRole('link', { name: 'Skip to content' })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.locator('#main')).toBeFocused();
  const open = page.getByRole('link', { name: /Open the largest confirmed change/ });
  for (let index = 0; index < 20 && !(await open.evaluate((node) => node === document.activeElement)); index += 1) {
    await page.keyboard.press('Tab');
  }
  await expect(open).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { level: 1 })).toBeFocused();
  await expect(page).toHaveTitle(/Head runs 21 reads/);
  await expect(page.getByText(/Lanes first differ at read 2/)).toBeVisible();
  await expect(page.getByText('Rejected')).toBeVisible();
  await page.getByRole('radio', { name: '2' }).focus();
  await page.keyboard.press('Space');
  await expect(page.getByRole('radio', { name: '2' })).toBeChecked();
});

test('several hundred statements stay a few nodes', async ({ page }, info) => {
  await stub(page, { [`GET /v1/runs/${RUN}/findings/${encodeURIComponent(KEY)}`]: (route) => json(route, data.finding({}, 400)) });
  await page.goto(FINDING_PATH);
  await expect(page.locator('.trace')).toBeVisible();
  await expect(page.locator('.trace-totals')).toContainText('401');
  expect(await page.locator('.trace-plot rect').count()).toBeLessThan(10);
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/finding-400-${info.project.name}.png` });
});

test('expired and unavailable evidence are said plainly', async ({ page }) => {
  await stub(page, {
    [`GET /v1/runs/${RUN}/findings/${encodeURIComponent(KEY)}`]: (route) =>
      json(route, data.finding({ evidence_status: 'expired', attempts: null })),
  });
  await page.goto(FINDING_PATH);
  await expect(page.getByText(/expired with the run's retention period/)).toBeVisible();
  await expect(page.locator('.trace')).toHaveCount(0);
  await audit(page, 'expired finding');
});

const STATES: [string, Parameters<typeof data.run>[0], RegExp, RegExp][] = [
  ['partial and inconclusive', { verdict: 'inconclusive', coverage: { required: 3, observed: 1 }, findings: [],
    missingness: [{ case: 'orders-20', metric: 'sql.select.count', reason: 'missing_pairs', detail: null }] },
    /Inconclusive: 2 of 3 required checks were not measured/, /Coverage is partial/],
  ['superseded', { state: 'superseded', verdict: null, current: false, superseded_by_run_id: NEWER, findings: [],
    measurements: [] }, /no longer applies to pull request #42/, /Open the newer run/],
  ['withdrawn pass', { current: false, verdict: 'pass', findings: [],
    decision: { outcome: 'pass', exit_code: 0, check_conclusion: null } },
    /no longer applies to pull request #42/, /not what the GitHub check shows/],
  ['replayed manual run', { current: false, pull_number: null },
    /Head runs 21 reads/, /A newer attempt of this comparison exists/],
  ['cancelled', { state: 'cancelled', verdict: null, findings: [], measurements: [], coverage: null },
    /Cancelled. No verdict was produced/, /cancelled before it produced a verdict/],
  ['failed', { state: 'failed', verdict: 'inconclusive', reason_code: 'app_unavailable', findings: [], measurements: [] },
    /The run failed/, /The application did not start/],
  ['expired artifacts', { artifacts: [{ key: 'evidence-1.json', size: 1, digest: 'd'.repeat(64), expires_at: '2026-01-01T00:00:00Z', expired: true }] },
    /Head runs 21 reads/, /passed its retention period/],
];

for (const [name, over, heading, text] of STATES) {
  test(`run state: ${name}`, async ({ page }, info) => {
    await stub(page, { [`GET /v1/runs/${RUN}`]: (route) => json(route, data.run(over)) });
    await page.goto(RUN_PATH);
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(heading);
    await expect(page.getByText(text).first()).toBeVisible();
    await expect(page.locator('.status .verdict-pass')).toHaveCount(0);
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/state-${name.replace(/ /g, '-')}-${info.project.name}.png`, fullPage: true });
    await audit(page, name);
  });
}

test('a withdrawn result shows no success conclusion, on the run, the finding or the list', async ({ page }) => {
  await stub(page, {
    [`GET /v1/runs/${RUN}`]: (route) => json(route, data.run({
      current: false, verdict: 'pass', decision: { outcome: 'pass', exit_code: 0, check_conclusion: null },
    })),
    [`GET /v1/repos/${REPO}/runs`]: (route) => json(route, { items: [
      data.summary({ current: false, verdict: 'pass' }),
      data.summary({ id: NEWER, current: false, pull_number: null }),
    ], next_cursor: null }),
  });
  await page.goto(RUN_PATH);
  await expect(page.locator('#main .notice').first()).toContainText('no longer applies');
  await expect(page.locator('.status')).toContainText('Recorded verdict: pass');
  await expect(page.locator('.status')).not.toContainText(/GitHub conclusion|success/);
  await page.goto(FINDING_PATH);
  await expect(page.locator('#main .notice').first()).toContainText('no longer applies');
  await page.goto(`/repos/${REPO}`);
  await expect(page.getByRole('row').filter({ hasText: '#42' })).toContainText('Out of date');
  await expect(page.getByRole('row').filter({ hasText: '#42' }).locator('.verdict-pass')).toHaveCount(0);
  await expect(page.getByRole('row').filter({ hasText: 'Manual' })).toContainText('A newer attempt exists');
  await audit(page, 'withdrawn list');
});

test('counts that could not be taken say not recorded, not zero', async ({ page }) => {
  const uncounted = data.finding();
  uncounted.attempts!.head = uncounted.attempts!.head.map((attempt) => ({ ...attempt, sql: [] }));
  const samples = { head: null, head_samples: [null, null, null] };
  await stub(page, {
    [`GET /v1/runs/${RUN}`]: (route) => json(route, data.run({ measurements: [
      data.measurement(samples),
      data.measurement({ ...samples, key: 'orders-20:inference.attempt.count', metric: 'inference.attempt.count' }),
    ] })),
    [`GET /v1/runs/${RUN}/findings/${encodeURIComponent(KEY)}`]: (route) => json(route, uncounted),
  });
  await page.goto(FINDING_PATH);
  await expect(page.getByText('SQL reads were not recorded for head')).toBeVisible();
  await expect(page.getByText('Model attempts were not recorded for head')).toBeVisible();
  await expect(page.locator('.trace')).toHaveCount(0);
  const head = page.getByRole('row').filter({ hasText: 'Head' }).filter({ hasText: 'matches expected' });
  await expect(head.locator('td[data-label="SQL reads"]')).toHaveText('not recorded');
  await expect(head.locator('td[data-label="Model attempts"]')).toHaveText('not recorded');
  await audit(page, 'uncounted finding');
});

const FAILURES: [number, string, RegExp][] = [
  [403, 'insufficient_role', /Your role does not allow this/],
  [404, 'run_not_found', /not found, or you have no access/],
  [429, 'slow_down', /Too many requests/],
  [503, 'database_unavailable', /database is unavailable/],
  [500, 'something_new', /Server detail/],
];

for (const [status, code, text] of FAILURES) {
  test(`failure ${status} ${code}`, async ({ page, watch }) => {
    watch.allow(status);
    await stub(page, { [`GET /v1/runs/${RUN}`]: (route) => problem(route, status, code) });
    await page.goto(RUN_PATH);
    await expect(page.getByRole('alert')).toContainText(text);
    await expect(page.getByRole('alert')).toContainText(code);
    await audit(page, `failure ${status}`);
  });
}

test('signed out shows the sign-in screen', async ({ page, watch }) => {
  watch.allow(401);
  await stub(page, { 'GET /v1/session': (route) => problem(route, 401, 'unauthenticated') });
  await page.goto(RUN_PATH);
  await expect(page.getByRole('link', { name: 'Sign in with GitHub' })).toHaveAttribute('href', '/v1/auth/github/start');
  await audit(page, 'sign in');
});

test('owner-only pages say so to other roles', async ({ page }) => {
  await stub(page, { 'GET /v1/session': (route) => json(route, data.session('reader')) });
  await page.goto(`/repos/${REPO}/settings`);
  await expect(page.getByText(/Settings are for repository owners/)).toBeVisible();
});

test('filters and cursor live in the address', async ({ page }) => {
  const seen: string[] = [];
  await stub(page, {
    [`GET /v1/repos/${REPO}/runs`]: (route) => {
      seen.push(new URL(route.request().url()).search);
      return json(route, data.runs);
    },
  });
  await page.goto(`/repos/${REPO}`);
  await page.getByLabel('Verdict').selectOption('fail');
  await page.getByRole('button', { name: 'Apply filters' }).click();
  await expect(page).toHaveURL(/\?verdict=fail$/);
  await page.getByRole('button', { name: 'Next page' }).click();
  await expect(page).toHaveURL(/cursor=next-page/);
  await expect.poll(() => seen.at(-1)).toBe('?verdict=fail&cursor=next-page');
});

test('polls an active run to completion with the entity tag, then stops', async ({ page }) => {
  await page.clock.install();
  const tags: (string | undefined)[] = [];
  let calls = 0;
  await stub(page, {
    [`GET /v1/runs/${RUN}`]: (route) => {
      calls += 1;
      tags.push(route.request().headers()['if-none-match']);
      const running = data.run({ state: 'running', verdict: null, decision: null, findings: [], measurements: [], coverage: null });
      if (calls === 1) return json(route, running, 200, { ETag: '"a"' });
      if (calls === 2) return route.fulfill({ status: 304, headers: { ETag: '"a"' } });
      return json(route, data.run(), 200, { ETag: '"b"' });
    },
  });
  await page.goto(RUN_PATH);
  const heading = page.getByRole('heading', { level: 1 });
  await expect(heading).toHaveText(/Running. No verdict yet/);
  await expect(page.getByTestId('announcer')).toHaveText('');
  await page.clock.runFor(5_100);
  await expect.poll(() => calls).toBe(2);
  await expect(heading).toHaveText(/Running/);
  await page.clock.runFor(5_100);
  await expect(heading).toHaveText(/Head runs 21 reads/);
  await expect(page.getByTestId('announcer')).toHaveText(/Head runs 21 reads/);
  await page.clock.runFor(30_000);
  expect(calls).toBe(3);
  expect(tags).toEqual([undefined, '"a"', '"a"']);
});

test('cancel sends the CSRF token and reuses the key when retried', async ({ page, watch }) => {
  watch.allow(503);
  const sent: Record<string, string>[] = [];
  await stub(page, {
    [`GET /v1/runs/${RUN}`]: (route) => json(route, data.run({ state: 'running', verdict: null, decision: null })),
    [`POST /v1/runs/${RUN}/cancel`]: (route) => {
      sent.push(route.request().headers());
      return sent.length === 1 ? problem(route, 503, 'database_unavailable') : json(route, { run_id: RUN, status_url: 'x' }, 202);
    },
  });
  await page.goto(RUN_PATH);
  await page.getByRole('button', { name: 'Cancel run' }).click();
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent[0]!['x-csrf-token']).toBe('test-csrf');
  expect(sent[1]!['idempotency-key']).toBe(sent[0]!['idempotency-key']);
});

test('a stale policy shows the latest version beside the draft, which survives', async ({ page, watch }, info) => {
  watch.allow(409);
  let current = data.policy(2);
  const matches: (string | undefined)[] = [];
  await stub(page, {
    [`GET /v1/repos/${REPO}/policy`]: (route) => json(route, current),
    [`PUT /v1/repos/${REPO}/policy`]: (route) => {
      matches.push(route.request().headers()['if-match']);
      if (matches.length === 1) {
        current = data.policy(3, 9);
        return problem(route, 409, 'policy_version_stale', { current_version: 3 });
      }
      return json(route, data.policy(4, 5));
    },
  });
  await page.goto(`/repos/${REPO}/settings`);
  const maximum = page.getByRole('group', { name: 'SQL reads per request' }).getByLabel('Maximum');
  await maximum.fill('5');
  await page.getByRole('button', { name: 'Preview changes' }).click();
  await page.getByRole('button', { name: 'Save new policy version' }).click();
  const conflict = page.getByRole('region', { name: 'Conflicting policy version' });
  await expect(conflict).toContainText('Version 3 was saved while you were editing');
  await expect(conflict.getByRole('row', { name: /SQL reads maximum/ })).toContainText('9');
  await expect(maximum).toHaveValue('5');
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/conflict-${info.project.name}.png`, fullPage: true });
  await audit(page, 'conflict');
  await conflict.getByRole('button', { name: /Review my draft/ }).click();
  await page.getByRole('button', { name: 'Save new policy version' }).click();
  await expect(page.getByText('Saved as version 4.')).toBeVisible();
  expect(matches).toEqual(['"2"', '"3"']);
});

test('hostile text from a pull request is shown as text', async ({ page }) => {
  const hostile = data.HOSTILE;
  const run = data.run({ author: hostile, findings: [{ ...data.run().findings[0]!, case: hostile, key: `${encodeURIComponent(hostile)}:sql.select.count` }] });
  await stub(page, {
    [`GET /v1/runs/${RUN}`]: (route) => json(route, run),
    [`GET /v1/repos/${REPO}/runs`]: (route) => json(route, { items: [data.summary({ author: hostile })], next_cursor: null }),
  });
  for (const path of [`/repos/${REPO}`, RUN_PATH]) {
    await page.goto(path);
    await expect(page.getByText(hostile).first()).toBeVisible();
    await expect(page.locator('img')).toHaveCount(0);
    await audit(page, `hostile ${path}`);
  }
  expect(await page.evaluate(() => (window as unknown as { __pwned?: number }).__pwned)).toBeUndefined();
});

test('a finding key with escapes reaches the API encoded once more', async ({ page, watch }) => {
  watch.allow(404);
  const key = 'a%2Fb%20c:sql.select.count';
  let asked = '';
  await stub(page);
  await page.route('**/v1/runs/*/findings/**', (route) => {
    asked = new URL(route.request().url()).pathname;
    return problem(route, 404, 'finding_not_found');
  });
  await page.goto(`${RUN_PATH}/findings/${encodeURIComponent(key)}`);
  await expect(page.getByRole('alert')).toContainText('Finding not found');
  expect(asked).toBe(`/v1/runs/${RUN}/findings/${encodeURIComponent(key)}`);
});

test('overview excludes obsolete failures and resets the filtered page', async ({ page }) => {
  await stub(page, {
    [`GET /v1/repos/${REPO}/runs`]: (route) => json(route, {
      items: [data.summary({ current: false }), data.summary({ id: NEWER, verdict: 'pass' })],
      next_cursor: null,
    }),
  });
  await page.goto(`/repos/${REPO}?author=reviewer&cursor=next`);
  const overview = page.getByRole('region', { name: 'Run overview' });
  await expect(overview.locator('.fail dd')).toHaveText('0');
  await expect(overview.locator('.pass dd')).toHaveText('1');
  await expect(overview.getByRole('link')).toHaveCount(0);
  await page.getByRole('button', { name: 'Reset filters' }).click();
  await expect(page).toHaveURL(`/repos/${REPO}`);
});

test('setup shows progress and switching from owner settings respects the new role', async ({ page }) => {
  await stub(page);
  await page.goto(`/setup?repo_id=${REPO}`);
  await expect(page.getByRole('progressbar')).toHaveAttribute('max', '4');
  await expect(page.getByText(/Next step —/)).toBeVisible();
  await page.goto(`/repos/${REPO}/settings`);
  await page.getByRole('combobox', { name: 'Repository' }).selectOption(NEWER);
  await expect(page).toHaveURL(`/repos/${NEWER}`);
});
